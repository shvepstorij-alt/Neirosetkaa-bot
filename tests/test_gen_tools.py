"""Офлайн-проверка инструментов. Конфигурация бота и .env не загружаются."""
import asyncio
import base64
import io
import shutil
import subprocess
import sys
import unittest
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock, patch

from aiogram import Dispatcher
from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.base import StorageKey
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import InputMediaDocument, InputMediaPhoto
from PIL import Image


def catalog():
    return {
        "tool_" + key: dict(name=key, credits=7, unit="sec" if key in ("talk", "recast") else "",
                           desc="Описание")
        for key in ("trend_photo", "trend_video", "multi", "photoshoot", "nobg", "product", "talk", "recast")
    }


cfg = NS(WEBAPP_BASE_URL="https://bot.test", GEN_TOOLS=catalog(), DISABLED_MODELS=set(), ADMIN_ID=42, dp=Dispatcher(),
         BOT_TOKEN="", EVOLINK_API_KEY="", FAL_API_KEY="", GEMINI_API_KEY="", MOTION_MODEL_ID="",
         _RETRY_STATUSES=set(), bot=Mock(), _photo_history={}, _video_history={},
         client_error_text=lambda e: "Ошибка", validate_gen_prompt=lambda text: (bool(text), "Нет промта"))

with patch.dict(sys.modules, config=cfg, db=NS(), common=NS(), asyncpg=Mock(), anthropic=Mock()):
    for module in ("gen_tools", "handlers_tools", "generation_api"):
        sys.modules.pop(module, None)
    import gen_tools as gen
    import generation_api as api
    import handlers_tools as h
    from gen_errors import GenError


def png(size=(256, 256)):
    buf = io.BytesIO()
    Image.new("RGB", size).save(buf, format="PNG")
    return buf.getvalue()


def message(mid=1):
    return NS(message_id=mid, from_user=NS(id=5), chat=NS(id=5), bot=NS(edit_message_text=AsyncMock()),
              answer=AsyncMock(), answer_document=AsyncMock(), answer_photo=AsyncMock(),
              answer_media_group=AsyncMock(), answer_video=AsyncMock(), edit_text=AsyncMock(),
              delete=AsyncMock(), photo=None, document=None, text=None, video=None, voice=None, audio=None)


def callback(action, msg):
    return NS(data=action, from_user=NS(id=5), message=msg, answer=AsyncMock())


class CatalogTests(unittest.TestCase):
    def test_live_price_and_visibility(self):
        with patch.object(cfg, "GEN_TOOLS", catalog()), patch.object(cfg, "DISABLED_MODELS", {"tool_talk"}):
            self.assertEqual(gen.tool_cost("tool_talk", 2.01), 21)
            self.assertEqual(gen.tool_cost("tool_recast", 5), 35)
            self.assertEqual(gen.tool_cost("tool_nobg", 6), 7)
            cfg.GEN_TOOLS["tool_talk"]["credits"] = 20
            self.assertEqual(gen.tool_cost("tool_talk", 2.01), 60)
            self.assertFalse(gen.tool_visible("tool_talk", 5))
            self.assertTrue(gen.tool_visible("tool_talk", 42))
            self.assertFalse(gen.tool_visible("unknown", 42))
            self.assertTrue(gen.tool_visible("tool_multi", 5))

    def test_video_trends_hidden_without_public_url(self):
        with patch.object(cfg, "WEBAPP_BASE_URL", ""):
            self.assertFalse(gen.tool_visible("tool_trend_video", 42))
            self.assertTrue(gen.tool_visible("tool_trend_photo", 42))

    def test_trends(self):
        self.assertEqual(len(gen.TRENDS), 26)
        self.assertEqual(len({t["id"] for t in gen.TRENDS}), 26)
        self.assertEqual(sum(t["kind"] == "photo" for t in gen.TRENDS), 21)
        self.assertEqual(len(gen.PHOTOSHOOT_STYLES), 6)
        for t in gen.TRENDS:
            self.assertRegex(t["id"], r"^[a-z0-9_]+$")
            if t["kind"] == "video":
                self.assertEqual(len(t["scenes"]), 4)
                self.assertEqual(t["scene"], t["scenes"][0][0])
                self.assertIn("{scene}", t["template"])
                self.assertTrue(t["motion"])
                for code, _, text in t["scenes"]:
                    selected = gen.with_scene(t, code)
                    self.assertEqual(selected["scene"], code)
                    self.assertEqual(selected["frame"], t["template"].replace("{scene}", text))
                    self.assertNotIn("{scene}", str(selected["motion"]))
            for word in ("face", "features", "age"):
                self.assertIn(word, t["frame"] if t["kind"] == "video" else t["prompt"])

    def check_screen(self, text, kb):
        self.assertLessEqual(len(text), 1024)
        for row in kb.inline_keyboard:
            for button in row:
                self.assertLessEqual(len(button.callback_data.encode()), 64)

    def test_screens_and_disabled(self):
        for section in ("trends", "tools"):
            self.check_screen(*h._menu(section, 5, 999999))
            with patch.object(cfg, "DISABLED_MODELS", set(cfg.GEN_TOOLS)):
                client, buttons = h._menu(section, 5, 0)
                self.assertIn("Скоро", client)
                self.assertNotIn("tl:pick:", str(buttons))
                admin, buttons = h._menu(section, 42, 0)
                self.assertIn("· тест", admin + str(buttons))
                self.check_screen(admin, buttons)
        for code in [*h._TRENDS, *(k for k in cfg.GEN_TOOLS if "trend" not in k)]:
            data = dict(key=code, id="a"*12, photos={"1": "f"})
            if code in h._TRENDS:
                data.update(trend=code, key="tool_trend_" + h._TRENDS[code]["kind"])
            if code == "tool_product":
                data.update(title="&"*60, benefits=["&"*1000]*3)
            if code == "tool_multi":
                data.update(prompt="&"*4000)
            self.check_screen(*h._photo_step(data))
            self.check_screen(*h._confirmation(data, 999999))
            self.check_screen("", h._after(data))


class Providers(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(patch.dict(sys.modules, common=NS(WEBAPP_BASE_URL="https://bot.test")))
        self.enterContext(patch.object(api, "FAL_API_KEY", "test"))
        self.queue = self.enterContext(patch.object(api, "_fal_queue_run", new_callable=AsyncMock))
        self.download = self.enterContext(patch.object(api, "_fal_download", new_callable=AsyncMock))
        self.queue.return_value = {"video": {"url": "https://test/video"}}
        self.download.return_value = b"video"

    async def test_trend_video(self):
        trend = gen.with_scene(h._TRENDS["alive"], "sea")
        frame = png() + bytes(3 * 1024**2)
        put = Mock(return_value="token")
        cache = {"token": "кадр", "other": "чужое"}
        common = NS(WEBAPP_BASE_URL="https://bot.test", _genimg_put=put, _GENIMG_CACHE=cache)
        with patch.dict(sys.modules, common=common), patch.object(gen, "_gemini", return_value=frame) as gemini:
            result = await gen.run_trend_video(b"photo", trend, "1:1")
        self.assertEqual(result, b"video")
        gemini.assert_awaited_once_with([b"photo"], trend["frame"], "9:16", "1K")
        put.assert_called_once_with(gen._shrink(frame), "image/jpeg")
        self.assertEqual(cache, {"other": "чужое"})  # ссылка на фото клиента закрыта
        self.queue.assert_awaited_once()
        self.assertEqual(self.queue.await_args.args, ("tbc/mischief/mischief-2/image-to-video", {
            "image_url": "https://bot.test/genimg?t=token", "duration": 5, "audio": True,
            "prompt": trend["motion"][5], "aspect_ratio": "9:16",
        }))

    async def test_trend_video_length(self):
        for seconds, extra in gen.TREND_SECONDS.items():
            trend = gen.with_scene(h._TRENDS["runway"], "bridge")
            with self.subTest(seconds=seconds), patch.object(gen, "_gemini", return_value=png()), \
                    patch.object(api, "_fal_image_ref", return_value="https://x"):
                await gen.run_trend_video(b"photo", trend, "9:16", seconds)
            payload = self.queue.await_args.args[1]
            self.assertEqual((payload["duration"], payload["prompt"]), (seconds, trend["motion"][seconds]))
            self.assertEqual(gen.tool_cost("tool_trend_video", seconds), gen.tool_cost("tool_trend_video") + extra)

    def test_every_video_scene_has_all_lengths(self):
        for trend in (t for t in gen.TRENDS if t["kind"] == "video"):
            for code, *_ in trend["scenes"]:
                motion = gen.with_scene(trend, code)["motion"]
                self.assertEqual(set(motion), set(gen.TREND_SECONDS), (trend["id"], code))
                self.assertEqual(len(set(motion.values())), 3, (trend["id"], code))

    async def test_trend_own_crops_from_top_and_horizontal_center(self):
        trend = h._TRENDS["alive"]
        for scene, size, aspect, canvas in (("", (300, 400), "16:9", (1344, 768)),
                                             ("own", (400, 400), "9:16", (768, 1344))):
            with self.subTest(aspect=aspect):
                image = Image.new("RGB", size, "black")
                image.paste("white", (size[0] // 2 - 10, 0, size[0] // 2 + 10, 20))
                buf = io.BytesIO()
                image.save(buf, "PNG")
                with patch.object(gen, "_gemini") as gemini, patch.object(api, "api_fal_animate_image") as animate:
                    await gen.run_trend_video(buf.getvalue(), gen.with_scene(trend, scene), aspect)
                gemini.assert_not_awaited()
                animate.assert_awaited_once()
                self.assertEqual(animate.await_args.kwargs["aspect_ratio"], aspect)
                self.assertTrue(animate.await_args.kwargs["_no_fallback"])
                with Image.open(io.BytesIO(animate.await_args.args[0])) as cropped:
                    self.assertEqual(cropped.size, canvas)
                    self.assertGreater(cropped.getpixel((canvas[0] // 2, 1))[0], 240)

    async def test_trend_frame_failure_stops_animation(self):
        error = GenError("safety", "Отказ")
        with patch.object(gen, "_gemini", side_effect=error) as gemini, \
                patch.object(api, "api_fal_animate_image") as animate, self.assertRaises(GenError) as raised:
            await gen.run_trend_video(b"photo", h._TRENDS["snow"], "16:9")
        self.assertIs(raised.exception, error)
        gemini.assert_awaited_once_with([b"photo"], h._TRENDS["snow"]["frame"], "16:9", "1K")
        animate.assert_not_awaited()

    async def test_trend_without_public_url_costs_nothing(self):
        with patch.dict(sys.modules, common=NS(WEBAPP_BASE_URL="")), patch.object(gen, "_gemini") as gemini, \
                self.assertRaises(GenError):
            await gen.run_trend_video(b"photo", h._TRENDS["snow"], "9:16")
        gemini.assert_not_awaited()
        self.queue.assert_not_awaited()

    async def test_trend_without_fal_key_costs_nothing(self):
        with patch.object(api, "FAL_API_KEY", ""), patch.object(gen, "_gemini") as gemini, \
                self.assertRaises(GenError):
            await gen.run_trend_video(b"photo", h._TRENDS["snow"], "9:16")
        gemini.assert_not_awaited()

    def test_transparent_portrait_gets_white_background(self):
        buf = io.BytesIO()
        Image.new("RGBA", (90, 160), (0, 0, 0, 0)).save(buf, "PNG")
        with Image.open(io.BytesIO(gen._portrait_frame(buf.getvalue(), "9:16"))) as frame:
            self.assertGreater(min(frame.getpixel((50, 50))), 245)

    def test_landscape_keeps_whole_vertical_portrait(self):
        photo = Image.new("RGB", (900, 1600), "blue")
        photo.paste("red", (0, 1500, 900, 1600))
        buf = io.BytesIO()
        photo.save(buf, "JPEG")
        with Image.open(io.BytesIO(gen._portrait_frame(buf.getvalue(), "16:9"))) as frame:
            self.assertEqual(frame.size, (1344, 768))
            red, _, blue = frame.getpixel((672, 755))
            self.assertGreater(red, 200)
            self.assertLess(blue, 60)

    async def test_trend_timeout(self):
        with patch.object(gen, "_gemini", return_value=b"frame"), \
                patch.object(api, "api_fal_animate_image", side_effect=asyncio.TimeoutError), \
                self.assertRaises(GenError) as raised:
            await gen.run_trend_video(b"photo", h._TRENDS["snow"], "9:16")
        self.assertEqual(raised.exception.kind, "timeout")

    async def test_photoshoot(self):
        # Четыре отдельных запроса с разным планом: одним запросом кадры выходят почти одинаковыми.
        self.queue.return_value = {"images": [{"url": "https://test/1"}]}
        self.download.side_effect = lambda url, **kw: url.encode()
        result = await gen.run_photoshoot([b"a", b"b"], "studio")
        self.assertEqual(result, [b"https://test/1"] * 4)
        prompts = set()
        for call in self.queue.await_args_list:
            model, payload = call.args
            self.assertEqual(model, "meta/muse-image-2/edit")
            prompt = payload.pop("prompt")
            self.assertIn("studio", prompt)
            prompts.add(prompt)
            self.assertEqual(payload, dict(image_urls=[api._data_uri(b"a"), api._data_uri(b"b")],
                                           num_images=1, aspect_ratio="3:4", output_format="jpeg"))
        self.assertEqual(len(prompts), 4)

    async def test_photoshoot_needs_every_frame(self):
        self.queue.side_effect = [{"images": [{"url": "https://test/1"}]}] * 3 + [GenError("provider", "x")]
        with self.assertRaises(GenError):
            await gen.run_photoshoot([b"a"], "studio")

    async def test_nobg(self):
        with self.assertRaises(GenError):
            await gen.run_nobg(png((255, 300)))
        self.queue.assert_not_awaited()
        self.queue.return_value = {"image": {"url": "https://test/image"}}
        await gen.run_nobg(png((5000, 500)))
        model, payload = self.queue.await_args.args
        self.assertEqual(model, "recraft/remove-background")
        self.assertEqual(payload["output_format"], "png")
        raw = base64.b64decode(payload["image_url"].partition(",")[2])
        with Image.open(io.BytesIO(raw)) as image:
            self.assertEqual(image.size, (4096, 410))

    async def test_talk_recast(self):
        image = api._data_uri(b"a")
        await gen.run_talk(b"a", "https://test/mp3")
        self.assertEqual(self.queue.await_args.args, ("heygen/avatar-6/turbo/image-to-video", {
            "image_url": image, "audio_url": "https://test/mp3", "resolution": "1080p",
        }))
        await gen.run_recast(b"a", "https://test/video")
        self.assertEqual(self.queue.await_args.args, ("fal-ai/recast-pro", {
            "video_url": "https://test/video", "reference_image_urls": [image], "resolution": "720p",
        }))
        self.queue.return_value = {}
        with self.assertRaises(GenError):
            await gen.run_recast(b"a", "https://test/video")

    async def test_gemini(self):
        with patch.object(api, "_gemini_generate", new_callable=AsyncMock) as generate:
            await gen.run_multi([b"a", b"b"], "Описание")
            _, model, parts = generate.await_args.args
            self.assertEqual(model, "gemini-nano-banana-3")
            self.assertEqual([p["inlineData"]["data"] for p in parts[:-1]], ["YQ==", "Yg=="])
            self.assertEqual(parts[-1], {"text": "Описание"})
            await gen.run_trend_photo(b"a", gen.TRENDS[0])
            self.assertEqual(generate.await_args.args[2][-1]["text"], gen.TRENDS[0]["prompt"])
            await gen.run_product(b"a", "Крем", ["Лёгкий", "Белый", "Нежный", "Лишнее"])
            args = generate.await_args.kwargs
            self.assertEqual((args["aspect_ratio"], args["image_size"]), ("3:4", "2K"))
            for text in ("Крем", "Лёгкий", "Белый", "Нежный"):
                self.assertIn(text, args["prompt"])
            self.assertNotIn("Лишнее", args["prompt"])

    @unittest.skipUnless(shutil.which("ffmpeg"), "Нет локального ffmpeg")
    async def test_audio_duration(self):
        voice = subprocess.check_output([
            "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "anullsrc=r=48000:cl=mono",
            "-t", "3", "-c:a", "libopus", "-f", "ogg", "pipe:1",
        ])
        mp3, seconds = await gen.prepare_audio(voice)
        self.assertTrue(mp3.startswith(b"ID3"))
        self.assertEqual(seconds, 3)


class Flow(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.state = FSMContext(storage=MemoryStorage(), key=StorageKey(bot_id=1, chat_id=5, user_id=5))
        self.msg = message()
        self.msg.edit_text.return_value = message(99)
        self.cb = callback("tl:go:test", self.msg)
        self.data = dict(id="test", key="tool_nobg", price=7, photos={"4": "photo"})
        self.db = NS(get_credits=AsyncMock(return_value=999), webgen_job_start=AsyncMock(return_value=True),
                     webgen_job_finish_refund=AsyncMock(return_value=True),
                     webgen_job_finish=AsyncMock(return_value=True), log_gen=AsyncMock())
        locks = set()

        def acquire(key):
            if key in locks:
                return False
            locks.add(key)
            return True

        async def send(method, *args, **kwargs):
            kwargs.pop("op_name")
            return await method(*args, **kwargs)

        self.common = NS(_new_webgen_id=lambda: "job1", _WORKER_ID="w",
                         generation_refund_text=lambda ok: "Кредиты возвращены" if ok else "Возврат проверяется",
                         try_acquire_click=Mock(side_effect=acquire),
                         release_click=Mock(side_effect=locks.discard),
                         _check_can_generate=AsyncMock(return_value=True),
                         mark_generation_active=AsyncMock(return_value=True),
                         unmark_generation_active=AsyncMock(), check_expiring_credits=AsyncMock(),
                         notify_admin_error=AsyncMock(), safe_send_media=send,
                         tg_file_proxy_url=AsyncMock(return_value="https://test/video"))
        self.enterContext(patch.object(h, "db", self.db))
        self.enterContext(patch.object(h, "common", self.common))
        self.enterContext(patch.object(cfg, "GEN_TOOLS", catalog()))
        self.enterContext(patch.object(cfg, "_record_generation", Mock(), create=True))
        self.download = self.enterContext(patch.object(h, "_download", AsyncMock(return_value=b"photo")))
        self.real_generate = h._generate
        self.generate = self.enterContext(patch.object(h, "_generate", AsyncMock(return_value=b"image")))

    async def ready(self):
        await self.state.set_data(self.data)
        await self.state.set_state(h.ToolState.confirm)

    async def test_refund_once(self):
        await self.ready()
        self.generate.side_effect = RuntimeError("provider")
        await h.run_confirmed(self.cb, self.state)
        self.assertEqual(self.db.webgen_job_start.await_args.args[1:3] + self.db.webgen_job_start.await_args.args[4:], (5, "tg_tool", 7))
        self.db.webgen_job_start.assert_awaited_once()
        self.assertEqual(self.db.webgen_job_finish_refund.await_args.args[2:], (5, 7))
        self.db.webgen_job_finish_refund.assert_awaited_once()
        self.common.release_click.assert_called_once()
        self.common.unmark_generation_active.assert_awaited_once_with(5)
        self.common.notify_admin_error.assert_awaited_once()

    async def test_trend_animation_failure_refunds_once_without_recreating_frame(self):
        self.data.update(key="tool_trend_video", trend="snow", aspect="9:16")
        await self.ready()
        self.generate.side_effect = self.real_generate
        error = GenError("provider", "Ошибка видео")
        with patch.dict(sys.modules, common=NS(WEBAPP_BASE_URL="https://bot.test")), \
                patch.object(api, "FAL_API_KEY", "test"), \
                patch.object(gen, "_gemini", return_value=b"frame") as gemini, \
                patch.object(api, "api_fal_animate_image", side_effect=error) as animate:
            await h.run_confirmed(self.cb, self.state)
        gemini.assert_awaited_once()
        animate.assert_awaited_once()
        self.assertIs(self.common.notify_admin_error.await_args.args[1], error)
        self.db.webgen_job_start.assert_awaited_once()
        self.db.webgen_job_finish_refund.assert_awaited_once()
        self.db.webgen_job_finish.assert_not_awaited()

    async def test_refused_slot(self):
        await self.ready()
        self.common.mark_generation_active.return_value = False
        self.msg.answer.side_effect = [RuntimeError("delivery"), None]
        await h.run_confirmed(self.cb, self.state)
        self.assertEqual(self.db.webgen_job_finish_refund.await_args.args[2:], (5, 7))
        self.db.webgen_job_finish_refund.assert_awaited_once()
        self.generate.assert_not_awaited()
        self.common.unmark_generation_active.assert_not_awaited()
        self.common.release_click.assert_called_once()

    async def test_original_delivered(self):
        await self.ready()
        self.msg.answer_photo.side_effect = RuntimeError("preview")
        await h.run_confirmed(self.cb, self.state)
        self.msg.answer_document.assert_awaited_once()
        self.db.webgen_job_finish_refund.assert_not_awaited()
        self.db.log_gen.assert_awaited_once_with(5, "edit", "tool_nobg", 7)
        self.common.unmark_generation_active.assert_awaited_once()
        self.common.notify_admin_error.assert_awaited_once()

    async def test_double_click_and_old_button(self):
        await self.ready()
        await asyncio.gather(*(h.run_confirmed(self.cb, self.state) for _ in range(2)))
        await h.run_confirmed(self.cb, self.state)
        self.db.webgen_job_start.assert_awaited_once()
        self.generate.assert_awaited_once()
        self.db.webgen_job_finish_refund.assert_not_awaited()
        caption = self.msg.answer_photo.await_args.kwargs["caption"]
        self.assertIn("Списано 7 кр | Остаток: 999 кр", caption)
        self.assertLessEqual(len(caption), 1024)

    async def test_reprice_and_disable(self):
        await self.ready()
        cfg.GEN_TOOLS["tool_nobg"]["credits"] = 15
        await h.run_confirmed(self.cb, self.state)
        self.assertEqual((await self.state.get_data())["price"], 15)
        await h.run_confirmed(self.cb, self.state)
        with patch.object(cfg, "DISABLED_MODELS", {"tool_nobg"}):
            self.cb.data = "tl:go:" + (await self.state.get_data())["id"]
            await h.run_confirmed(self.cb, self.state)
        self.db.webgen_job_start.assert_not_awaited()

    async def test_no_consent(self):
        for key in h._CONSENT:
            self.data.update(key=key, seconds=7, price=49)
            await self.ready()
            await h.run_confirmed(self.cb, self.state)
            await h._confirm(self.msg, self.state)
            button = self.msg.answer.await_args.kwargs["reply_markup"].inline_keyboard[0][0]
            self.assertEqual(button.text, "✅ Есть согласие человека")
            self.assertLessEqual(len(button.callback_data.encode()), 64)
            await h.tool_step(callback(button.callback_data, self.msg), self.state)
            self.assertTrue((await self.state.get_data())["consent"])
            self.assertEqual(await self.state.get_state(), h.ToolState.confirm)
        self.db.webgen_job_start.assert_not_awaited()
        self.generate.assert_not_awaited()

    async def test_no_ffmpeg(self):
        self.data.update(key="tool_talk", seconds=5, price=35, consent=True, audio="voice")
        await self.ready()
        with patch.object(subprocess, "run", side_effect=FileNotFoundError):
            await h.run_confirmed(self.cb, self.state)
        self.db.webgen_job_start.assert_not_awaited()
        self.generate.assert_not_awaited()

    async def test_album(self):
        await h.choose_tool(callback("tl:pick:tool_multi", self.msg), self.state)
        messages = []
        for i in [11, 10, 14, 13, 12]:
            msg = message(i)
            msg.media_group_id = "1234"
            file = NS(file_id=str(i), file_size=500, mime_type="image/png")
            if i % 2:
                msg.photo = [file]
            else:
                msg.document = file
            messages.append(msg)
        await asyncio.gather(*(h.tool_input(m, self.state) for m in messages))
        data = await self.state.get_data()
        self.assertEqual(len(data["photos"]), 5)
        await h.tool_step(callback("tl:done:" + data["id"], self.msg), self.state)
        prompt = message(15)
        prompt.text = "Собери вместе"
        await h.tool_input(prompt, self.state)
        self.db.webgen_job_start.assert_not_awaited()
        self.cb.data = "tl:go:" + (await self.state.get_data())["id"]
        await h.run_confirmed(self.cb, self.state)
        self.assertEqual([c.args[0] for c in self.download.await_args_list], list(map(str, range(10, 15))))
        self.generate.assert_awaited_once()

    async def test_two_albums(self):
        self.data.update(key="tool_photoshoot", style="studio")
        await self.ready()
        self.generate.return_value = [b"jpeg"] * 4
        await h.run_confirmed(self.cb, self.state)
        docs, previews = self.msg.answer_media_group.await_args_list
        for call, cls in ((docs, InputMediaDocument), (previews, InputMediaPhoto)):
            media = call.kwargs["media"]
            self.assertEqual(len(media), 4)
            self.assertTrue(all(isinstance(item, cls) for item in media))
        self.assertLessEqual(len(previews.kwargs["media"][0].caption), 1024)
        self.db.webgen_job_finish_refund.assert_not_awaited()


    async def test_recast_large_video(self):
        self.data.update(key="tool_recast", consent=True, video="clip", mime="video/mp4",
                         price=42, seconds=6)
        await self.ready()
        self.generate.return_value = b"original video"
        with (patch.object(h, "_VIDEO_LIMIT", 6),
              patch.object(api, "compress_video", AsyncMock(return_value=b"small")) as compress,
              patch.object(api, "upload_large_file", AsyncMock(return_value="https://test/file")) as upload):
            await h.run_confirmed(self.cb, self.state)
        self.common.tg_file_proxy_url.assert_awaited_once_with("clip", "video/mp4")
        self.assertEqual(self.db.webgen_job_start.await_args.args[1:3] + self.db.webgen_job_start.await_args.args[4:], (5, "tg_tool", 42))
        self.db.webgen_job_start.assert_awaited_once()
        compress.assert_awaited_once_with(b"original video")
        upload.assert_awaited_once_with(b"original video", "original.mp4")
        self.assertIn("https://test/file", self.msg.answer.await_args.args[0])
        self.assertEqual(self.msg.answer_video.await_args.args[0].data, b"small")
        self.db.webgen_job_finish_refund.assert_not_awaited()

    async def test_talk_price_from_mp3_and_consent(self):
        self.data.update(key="tool_talk")
        await self.state.set_data(self.data)
        await self.state.set_state(h.ToolState.audio)
        self.msg.voice = NS(file_id="voice", file_size=501, duration=2)
        with patch.object(gen, "prepare_audio", AsyncMock(return_value=(b"mp3", 2.2))):
            await h.tool_input(self.msg, self.state)
            self.assertEqual(await self.state.get_state(), h.ToolState.consent)
            await h.tool_step(callback("tl:consent:test", self.msg), self.state)
            data = await self.state.get_data()
            self.assertEqual(data["price"], 21)
            self.db.webgen_job_start.assert_not_awaited()
            self.cb.data = "tl:go:" + data["id"]
            await h.run_confirmed(self.cb, self.state)
        self.assertEqual(self.db.webgen_job_start.await_args.args[1:3] + self.db.webgen_job_start.await_args.args[4:], (5, "tg_tool", 21))
        self.db.webgen_job_start.assert_awaited_once()
        self.assertEqual(self.generate.await_args.args[2], "data:audio/mpeg;base64,bXAz")

    async def test_registered_filters_and_step_buttons(self):
        for handler in cfg.dp.message.handlers:
            matches, _ = await handler.check(self.msg, raw_state="Other:waiting")
            self.assertFalse(matches)
            matches, _ = await handler.check(self.msg, raw_state=h.ToolState.photos.state)
            self.assertTrue(matches)
        for handler in cfg.dp.callback_query.handlers:
            for action in ("menu_trends", "menu_tools", "tl:pick:tool_multi", "tl:go:test", "tl:skip:test"):
                matches, _ = await handler.check(callback(action, self.msg), raw_state="Other:waiting")
                self.assertFalse(matches)

        for code in ("greeting", "tool_photoshoot", "tool_product"):
            await h.choose_tool(callback("tl:pick:" + code, self.msg), self.state)
            photo = message(4)
            photo.photo = [NS(file_id="f", file_size=100)]
            await h.tool_input(photo, self.state)
            if code == "tool_photoshoot":
                data = await self.state.get_data()
                await h.tool_step(callback("tl:done:" + data["id"], self.msg), self.state)
                call = self.msg.edit_text.await_args
            elif code == "tool_product":
                title = message(5)
                title.text = "Товар"
                await h.tool_input(title, self.state)
                call = title.answer.await_args
            else:
                call = photo.answer.await_args
            rows = call.kwargs["reply_markup"].inline_keyboard
            for row in rows:
                for btn in row:
                    self.assertLessEqual(len(btn.callback_data.encode()), 64)
            await h.tool_step(callback(rows[0][0].callback_data, self.msg), self.state)
            if code == "greeting":
                self.assertEqual(await self.state.get_state(), h.ToolState.length)
                rows = self.msg.edit_text.await_args.kwargs["reply_markup"].inline_keyboard
                await h.tool_step(callback(rows[2][0].callback_data, self.msg), self.state)
                data = await self.state.get_data()
                self.assertEqual((data["seconds"], data["price"]), (15, gen.tool_cost("tool_trend_video", 15)))
                self.assertIn("15 сек", self.msg.edit_text.await_args.args[0])
            self.assertEqual(await self.state.get_state(), h.ToolState.confirm)
        self.db.webgen_job_start.assert_not_awaited()
