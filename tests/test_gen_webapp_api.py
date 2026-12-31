"""Офлайн-проверки Фотобудки. Не загружаем настройки бота, не обращаемся к сети и БД."""

import asyncio
import base64
import io
import json
import subprocess
import sys
import unittest
import wave
from itertools import count
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, MagicMock, Mock, patch

from aiogram import Dispatcher
from aiohttp import web
from PIL import Image

cfg = MagicMock(ADMIN_ID=42, dp=Dispatcher())
common = NS()
db = NS()
with patch.dict(sys.modules, config=cfg, common=common, db=db, asyncpg=Mock(), anthropic=Mock()):
    for module in ("generation_api", "gen_tools", "handlers_tools", "gen_webapp_api"):
        sys.modules.pop(module, None)
    import gen_webapp_api as gen


def uri(raw, mime="image/png"):
    return f"data:{mime};base64," + base64.b64encode(raw).decode("ascii")


def png():
    buf = io.BytesIO()
    Image.new("RGB", (640, 320), "blue").save(buf, "PNG")
    return buf.getvalue()


PHOTO = png()
IMAGE = uri(PHOTO)
SINGLE = dict(tool="tool_nobg", photos=[IMAGE], price=7)
TREND = dict(tool="tool_trend_video", photos=[IMAGE], trend="snow", aspect="9:16", price=7)


def audio():
    buf = io.BytesIO()
    with wave.open(buf, "wb") as out:
        out.setparams((1, 2, 8000, 0, "NONE", ""))
        out.writeframes(bytes(8000 * 2 * 3))
    return buf.getvalue()


def video():
    return subprocess.run([
        gen.api.ffmpeg_bin(), "-v", "error", "-f", "lavfi", "-i", "color=s=64x64:r=2:d=5",
        "-c:v", "mpeg4", "-movflags", "frag_keyframe+empty_moov", "-f", "mp4", "pipe:1",
    ], check=True, capture_output=True, timeout=15).stdout


class PhotoBoothTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        cfg.GEN_TOOLS = {
            "tool_" + key: dict(name="✨ " + key, credits=7, desc="Описание", internal="закупка",
                                unit="sec" if key in ("talk", "recast") else "")
            for key in ("nobg", "multi", "trend_photo", "trend_video", "photoshoot", "product", "talk", "recast")
        }
        cfg.DISABLED_MODELS = {"old"}
        card = dict(name="⚡ Тест", credits=10, internal="закупка")
        cfg.IMAGE_MODELS = {"old": card, "new": dict(card, speed="быстро")}
        cfg.EDIT_MODELS = {"edit": card}
        cfg.VIDEO_MODELS = {"vid": dict(card, durations={5: (10, ""), 10: (17, "")})}
        cfg.ANIM_MODELS = {"anim": dict(card, duration=6, two_frames=True)}
        cfg.upscale_cost = Mock(return_value=39)
        cfg.validate_gen_prompt = Mock(side_effect=lambda s: (len(s) >= 2 and "нельзя" not in s, "Ошибка"))
        cfg._record_generation = Mock()
        cfg.claude_client = MagicMock()
        common._verify_tg_init_data = {"user": 5, "admin": 42}.get
        common._webgen_guard = AsyncMock(return_value=(True, "", "click"))
        common._webgen_done = AsyncMock()
        common._webgen_err_resp = lambda err: web.json_response(dict(ok=False, error=err))
        common._web_access_denied = AsyncMock(return_value=("", ""))
        common._webgen_reason_short = str
        common._webgen_fail = AsyncMock(return_value="Не получилось.")
        common.generation_refund_text = lambda ok: "Возвращены" if ok else "Возврат ожидается"
        common.check_expiring_credits = AsyncMock()
        common._GENVID_JOBS = {}
        common._GENIMG_CACHE = {}
        common._genvid_gc = Mock()
        common._webgen_dup = AsyncMock(side_effect=lambda uid, body: (str(len(common._GENVID_JOBS) + 1), None))
        common._WORKER_ID = "worker"
        common.WEBAPP_BASE_URL = "https://example.invalid/"
        common._NO_CACHE_HEADERS = {"Cache-Control": "no-store"}

        tokens = count(1)

        def put(raw, mime):
            token = str(next(tokens))
            common._GENIMG_CACHE[token] = (raw, mime)
            return token

        common._genimg_put = put
        self.bot = common.bot = AsyncMock()
        docs = [NS(document=NS(file_id=f"doc{i}")) for i in range(4)]
        self.bot.send_document.return_value = docs[0]
        self.bot.send_media_group.return_value = docs
        self.bot.send_video.return_value = NS(video=NS(file_id="clip"))
        self.conn = NS(execute=AsyncMock())
        self.pool = MagicMock(execute=AsyncMock(), fetchrow=AsyncMock(return_value=None), fetchval=AsyncMock())
        self.pool.acquire.return_value.__aenter__.return_value = self.conn
        db.get_pool = AsyncMock(return_value=self.pool)
        db.get_credits = AsyncMock(return_value=100)
        db.webgen_job_start = AsyncMock(return_value=True)
        db.webgen_job_finish = AsyncMock(return_value=True)
        db.webgen_job_finish_refund = AsyncMock(return_value=True)
        db.log_gen = AsyncMock()
        self.providers = {}
        for name in ("nobg", "trend_photo", "trend_video", "multi", "product", "talk", "recast", "photoshoot"):
            method = AsyncMock(return_value=PHOTO)
            self.providers[name] = method
            self.enterContext(patch.object(gen.tools, "run_" + name, method))
        self.enterContext(patch.object(gen.api, "upload_large_file", AsyncMock(return_value="https://example.invalid")))
        self.app = web.Application()
        gen.register_routes(self.app)
        self.routes = {r.resource.canonical: r.handler for r in self.app.router.routes() if r.method == "POST"}

    async def drain(self):
        while gen._TASKS:
            await asyncio.gather(*tuple(gen._TASKS), return_exceptions=True)
            await asyncio.sleep(0)

    async def asyncTearDown(self):
        await self.drain()
        if common._webgen_guard.return_value[0]:
            self.assertEqual(common._webgen_guard.await_count, common._webgen_done.await_count)

    async def post(self, path="tool", auth="user", status=200, **body):
        if auth is not None:
            body["initData"] = auth
        response = await self.routes["/api/gen/" + path](NS(json=AsyncMock(return_value=body)))
        self.assertEqual(response.status, status, response.text)
        return json.loads(response.text)

    async def result(self, path="tool", **body):
        response = await self.post(path, **body)
        self.assertTrue(response["ok"], response)
        await self.drain()
        return await self.post("job", job=response["job"])

    def inserts(self):
        return [call.args[1:] for call in self.conn.execute.await_args_list if call.args[0].startswith("INSERT")]

    async def test_auth(self):
        self.assertEqual(len(self.routes), 8)
        for path in self.routes:
            for auth in (None, "bad", []):
                result = await self.post(path.split("/")[-1], auth=auth, status=403)
                self.assertEqual(result, {"ok": False, "error": "auth"})
        db.get_credits.assert_not_awaited()

    async def test_page(self):
        with patch.object(gen, "_PAGE") as page:
            page.read_text.return_value = "Фотобудка"
            response = await gen.page(None)
            self.assertEqual(response.headers["Cache-Control"], "no-store")
            self.assertTrue(response.compression)
            page.read_text.side_effect = FileNotFoundError
            self.assertEqual((await gen.page(None)).status, 404)

    async def test_catalog_and_visibility(self):
        cfg.DISABLED_MODELS.add("tool_trend_video")
        catalog = await self.post("boot")
        self.assertFalse(catalog["admin"])
        self.assertEqual([c["name"] for c in catalog["image"]], ["Тест"])
        self.assertEqual(catalog["video"][0]["durations"][-1], {"d": 10, "credits": 17})
        self.assertTrue(catalog["anim"][0]["two_frames"])
        self.assertTrue(all(t["kind"] == "photo" for t in catalog["trends"]))
        self.assertNotIn("tool_trend_video", str(catalog))
        self.assertEqual(catalog["trend_seconds"], [])
        admin = await self.post("boot", auth="admin")
        self.assertTrue(admin["admin"])
        self.assertEqual([x["credits"] for x in admin["trend_seconds"]], [7, 33, 57])
        self.assertEqual([m["key"] for m in admin["tools"] if m["test"]], ["tool_trend_video"])
        for word in ("prompt", "закупка", gen.tools.PHOTOSHOOT_STYLES["studio"][1]):
            self.assertNotIn(word, str(admin))
        self.assertTrue(all(set(t) == {"id", "title", "kind", "scenes"} for t in admin["trends"]))
        self.assertEqual((await self.post(**TREND, status=400))["error"], "tool")
        db.webgen_job_start.assert_not_awaited()
        self.assertTrue((await self.post(**TREND, auth="admin"))["ok"])
        await self.drain()
        self.providers["trend_video"].assert_awaited_once()
        self.assertEqual(self.providers["trend_video"].await_args.args[-1], 5)
        self.assertEqual((await self.post(**dict(TREND, seconds=15), auth="admin"))["error"], "price")
        self.assertTrue((await self.post(**dict(TREND, seconds=15, price=57), auth="admin"))["ok"])
        await self.drain()
        self.assertEqual(self.providers["trend_video"].await_args.args[-1], 15)
        common._webgen_done.assert_awaited_with(42, "click")

    async def test_invalid_before_charge(self):
        for params, error in [
            (dict(photos=[]), "photos"), (dict(photos=[IMAGE] * 2), "photos"),
            (dict(tool="tool_multi", prompt="идея"), "photos"),
            (dict(tool="tool_multi", prompt="идея", photos=[IMAGE] * 6), "photos"),
            (dict(tool="tool_photoshoot", style="studio", photos=[IMAGE] * 4), "photos"),
            (dict(tool="tool_photoshoot", style="нет"), "style"),
            (dict(TREND, scene="нет такого"), "scene"),
            (dict(TREND, trend="card"), "trend"), (dict(TREND, aspect="ошибка"), "aspect"),
            (dict(TREND, aspect="1:1"), "aspect"),
            (dict(TREND, seconds=7), "seconds"), (dict(TREND, seconds="10"), "seconds"),
            (dict(TREND, seconds=True), "seconds"),
            (dict(tool="tool_trend_photo", trend="snow"), "trend"),
            (dict(tool="tool_multi", prompt="нельзя", photos=[IMAGE] * 2), "prompt"),
            (dict(tool="tool_product", title="нельзя"), "prompt"),
            (dict(tool="tool_product", title="штатив", benefits=["нельзя"]), "prompt"),
            (dict(tool="tool_product", title="штатив", benefits=["да"] * 4), "benefits"),
            (dict(tool="tool_product", title="я" * 61), "title"),
            (dict(tool="tool_talk", consent=1), "consent"), (dict(tool="tool_recast"), "consent"),
            (dict(photos=[uri(PHOTO[:100])]), "image"), (dict(photos=[uri(b"no" * 200)]), "image"),
            (dict(tool="tool_recast", consent=True, media=uri(audio(), "video/mp4")), "media"),
        ]:
            with self.subTest(error=error):
                response = await self.post(**{**SINGLE, **params}, status=400)
                self.assertEqual(response["error"], error)
        db.webgen_job_start.assert_not_awaited()
        common._webgen_guard.assert_not_awaited()

    async def test_price_and_credits(self):
        for path, data, cost in (("tool", SINGLE, 7), ("upscale", dict(image=IMAGE), 39)):
            result = await self.post(path, **dict(data, price=1))
            self.assertEqual((result["error"], result["need"]), ("price", cost))
        db.get_credits.return_value = 2
        result = await self.post(**SINGLE)
        self.assertEqual((result["error"], result["need"], result["have"]), ("credits", 7, 2))
        db.webgen_job_start.assert_not_awaited()
        db.get_credits.return_value = 100
        db.webgen_job_start.return_value = False
        self.assertEqual((await self.post(**SINGLE))["error"], "credits")
        db.webgen_job_finish_refund.assert_not_awaited()
        self.providers["nobg"].assert_not_awaited()

    async def test_price_changed_during_guard(self):
        async def guard(*args):
            cfg.GEN_TOOLS["tool_nobg"]["credits"] = 9
            return True, "", "click"

        common._webgen_guard.side_effect = guard
        self.assertEqual((await self.post(**SINGLE))["need"], 9)
        db.webgen_job_start.assert_not_awaited()

    async def test_busy_does_not_release_another_job(self):
        common._webgen_guard.return_value = False, "busy", "other"
        self.assertEqual((await self.post(**SINGLE))["error"], "busy")
        db.webgen_job_start.assert_not_awaited()
        common._webgen_done.assert_not_awaited()

    async def test_invalid_upscale(self):
        for raw in (PHOTO[:-20], audio()):
            result = await self.post("upscale", image=uri(raw), price=39, status=400)
            self.assertEqual(result["error"], "image")
        db.webgen_job_start.assert_not_awaited()

    async def test_done_after_delivery(self):
        sending = asyncio.Event()
        finish = asyncio.Event()

        async def send(*args, **kwargs):
            sending.set()
            await finish.wait()
            return NS(document=NS(file_id="original"))

        self.bot.send_document.side_effect = send
        await self.post(**SINGLE)
        try:
            await asyncio.wait_for(sending.wait(), 3)
            self.assertEqual((await self.post("job", job="1"))["status"], "pending")
        finally:
            finish.set()
        await self.drain()
        response = await self.post("job", job="1")
        self.assertEqual(response["status"], "done")
        self.assertEqual(response["items"][0]["fid"], "original")
        self.assertEqual(self.inserts()[0][4], "original")

    async def test_photo(self):
        response = await self.post(**SINGLE)
        self.assertEqual(response, dict(ok=True, job="1", cost=7, credits=93))
        self.assertEqual((await self.post("job", job="1"))["status"], "pending")
        await self.drain()
        result = await self.post("job", job="1")
        self.assertEqual((result["status"], result["kind"]), ("done", "image"))
        self.assertEqual(result["items"], [dict(token="1", fid="doc0")])
        self.assertEqual(common._GENIMG_CACHE["1"], (PHOTO, "image/png"))
        self.bot.send_document.assert_awaited_once()
        self.bot.send_photo.assert_awaited_once()
        db.webgen_job_finish.assert_awaited_once_with("1", "done")
        db.log_gen.assert_awaited_once_with(5, "edit", "tool_nobg", 7)
        cfg._record_generation.assert_called_once_with(5, cfg._photo_history)
        uid, thumb, title, kind, fid, repeat = self.inserts()[0]
        self.assertEqual(repeat, '{"tool": "tool_nobg"}')
        self.assertEqual((uid, title, kind, fid), (5, "✨ nobg", "image", "doc0"))
        self.assertLessEqual(len(thumb), 250000)
        with Image.open(io.BytesIO(base64.b64decode(thumb.split(",")[1]))) as img:
            self.assertEqual((img.format, img.size), ("JPEG", (480, 240)))
        self.assertIn("LIMIT 40", self.conn.execute.await_args.args[0])

    async def test_album(self):
        self.providers["photoshoot"].return_value = [PHOTO] * 4
        result = await self.result(tool="tool_photoshoot", style="studio", photos=[IMAGE] * 3, price=7)
        self.assertEqual(len(self.bot.send_media_group.await_args.kwargs["media"]), 4)
        self.assertEqual([i["fid"] for i in result["items"]], [f"doc{i}" for i in range(4)])
        self.assertEqual(len(self.inserts()), 4)
        db.webgen_job_start.assert_awaited_once()

    async def test_video_and_audio_content(self):
        clip = await asyncio.to_thread(video)
        self.providers["recast"].return_value = clip
        params = dict(tool="tool_recast", consent=True, media=uri(clip, "audio/wav"),
                      photos=[IMAGE], price=35)
        result = await self.result(**params)
        self.assertEqual((result["kind"], result["items"][0]["fid"]), ("video", "clip"))
        self.assertTrue(self.inserts()[0][1].startswith("data:image/jpeg;base64,"))
        self.assertEqual(self.providers["recast"].await_args.args[1], "https://example.invalid/genimg?t=1")
        self.assertNotIn("1", common._GENIMG_CACHE)
        self.bot.send_video.assert_awaited_once()
        db.log_gen.assert_awaited_once_with(5, "video", "tool_recast", 35)
        self.assertEqual((await self.post(**dict(params, tool="tool_talk"), status=400))["error"], "media")
        self.providers["talk"].return_value = clip
        result = await self.result(**dict(params, tool="tool_talk", media=uri(audio()), price=21))
        self.assertEqual(result["status"], "done")
        self.assertTrue(self.providers["talk"].await_args.args[1].startswith("data:audio/mpeg;base64,"))

    async def test_duration_limits(self):
        with patch.object(gen, "_media_type", return_value="video/mp4"):
            for seconds in (4.49, 20.51):
                with patch.object(gen.tools, "video_seconds", AsyncMock(return_value=seconds)):
                    result = await self.post(tool="tool_recast", consent=True, photos=[IMAGE],
                                             media=IMAGE, seconds=10, price=70, status=400)
                    self.assertEqual(result["error"], "media")
            with patch.object(gen.tools, "prepare_audio", AsyncMock(return_value=(b"audio", 60.1))):
                result = await self.post(tool="tool_talk", consent=True, photos=[IMAGE],
                                         media=IMAGE, price=420, status=400)
                self.assertEqual(result["error"], "media")
        db.webgen_job_start.assert_not_awaited()

    async def test_large_video_link(self):
        with patch.object(gen.chat, "_VIDEO_LIMIT", 1):
            result = await self.result(**TREND)
        self.assertEqual(result["url"], "https://example.invalid")
        self.bot.send_message.assert_awaited_once()
        self.bot.send_video.assert_not_awaited()
        self.assertEqual(self.inserts()[0][1], "")

    async def test_upscale(self):
        plan = Mock(return_value=(PHOTO, 2))
        with patch.dict(sys.modules, handlers_generation=NS(_upscale_plan=plan)), \
                patch.object(gen.api, "_fal_queue_run", AsyncMock(return_value={"image": {"url": "out"}})) as run, \
                patch.object(gen.api, "_fal_download", AsyncMock(return_value=PHOTO)):
            result = await self.result("upscale", image=IMAGE, price=39)
        self.assertEqual(result["status"], "done")
        self.assertEqual(db.webgen_job_start.await_args.args, ("1", 5, "edit", "clarity_4x", 39))
        self.assertEqual(run.await_args.args[1]["scale"], 2)
        plan.assert_called_once_with(PHOTO)

    async def test_provider_failure(self):
        self.providers["nobg"].side_effect = RuntimeError("сбой")
        result = await self.result(**SINGLE)
        self.assertEqual(result["status"], "error")
        self.assertIn("Возвращены", result["msg"])
        db.webgen_job_finish_refund.assert_awaited_once_with("1", "сбой", 5, 7)
        db.webgen_job_finish.assert_not_awaited()

    async def test_incomplete_album(self):
        self.providers["photoshoot"].return_value = [PHOTO] * 3
        result = await self.result(tool="tool_photoshoot", style="studio", photos=[IMAGE], price=7)
        self.assertEqual(result["status"], "error")
        db.webgen_job_finish_refund.assert_awaited_once()
        self.bot.send_media_group.assert_not_awaited()

    async def test_delivery_failure(self):
        self.bot.send_document.side_effect = RuntimeError()
        result = await self.result(**SINGLE)
        self.assertEqual(result["status"], "done")
        self.assertIn(result["items"][0]["token"], common._GENIMG_CACHE)
        self.assertIsNone(self.inserts()[0][4])
        db.webgen_job_finish_refund.assert_not_awaited()

    async def test_cancel(self):
        self.providers["nobg"].side_effect = asyncio.CancelledError
        result = await self.result(**SINGLE)
        self.assertEqual(result["status"], "error")
        db.webgen_job_finish_refund.assert_awaited_once()

    async def test_cancel_before_start(self):
        await self.post(**SINGLE)
        next(iter(gen._TASKS)).cancel()
        await self.drain()
        db.webgen_job_finish_refund.assert_awaited_once()
        self.providers["nobg"].assert_not_awaited()

    async def test_start_failure(self):
        db.webgen_job_start.side_effect = RuntimeError()
        await self.post(**SINGLE, status=500)
        self.providers["nobg"].assert_not_awaited()
        db.webgen_job_finish_refund.assert_not_awaited()

    async def test_job_owner_and_restart(self):
        await self.result(**SINGLE)
        self.assertEqual((await self.post("job", job="1", auth="admin", status=404))["error"], "notfound")
        db.get_pool.reset_mock()
        common._GENVID_JOBS.clear()
        await self.post("job", job="1", auth="admin", status=404)
        query, job, uid = self.pool.fetchrow.await_args.args
        self.assertIn("job_id=$1 AND user_id=$2", query)
        self.assertEqual((job, uid), ("1", 42))
        for status, expected in [("running", "pending"), ("done", "done"), ("lost", "error"), ("error", "error")]:
            self.pool.fetchrow.return_value = dict(kind="tg_tool", model_key="tool_talk", status=status, refunded=1)
            result = await self.post("job", job="1")
            self.assertEqual((result["status"], result["kind"], result["items"]), (expected, "video", []))
            if expected == "done":
                self.assertEqual(result["msg"], "Результат в чате с ботом")
            if expected == "error":
                self.assertIn("Возвращены", result["msg"])

    async def test_download_and_resend_from_album(self):
        self.assertEqual((await self.post("file", id=11))["error"], "nosrc")      # чужая или удалённая запись
        self.assertEqual(self.pool.fetchrow.await_args.args[1:], (11, 5))
        self.pool.fetchrow.return_value = dict(fid="doc", kind="image", prompt="кот", repeat=None, created_at=None)
        note = dict(caption=gen.gen_caption.album(self.pool.fetchrow.return_value), parse_mode="HTML")
        self.assertIn("кот", note["caption"])
        self.bot.download_file.side_effect = lambda path: io.BytesIO(PHOTO)
        got = await self.post("file", fid="doc")
        self.assertEqual(self.pool.fetchrow.await_args.args[1:], ("doc", 5))
        self.assertEqual(got["name"], "neirosetka.png")
        self.assertEqual(common._GENIMG_CACHE[got["url"].split("t=")[1]][0], PHOTO)
        self.assertTrue((await self.post("to-chat", id=11))["ok"])
        self.bot.send_document.assert_awaited_with(5, "doc", **note)
        self.bot.send_document.side_effect = RuntimeError      # старая запись с обычным фото
        self.assertTrue((await self.post("to-chat", id=11))["ok"])
        self.bot.send_photo.assert_awaited_with(5, "doc", **note)

    async def test_large_video_download(self):
        self.pool.fetchrow.return_value = dict(fid="cl ip", kind="video", prompt="", repeat=None, created_at=None)
        self.assertEqual((await self.post("file", id=11))["url"], "/genvidf?fid=cl%20ip")
        self.bot.get_file.side_effect = RuntimeError("file is too big")
        with patch.object(gen.gen_files, "source", AsyncMock(return_value="https://v3b.fal.media/x.mp4")), \
                patch.object(gen.gen_files, "alive", AsyncMock(side_effect=[True, False])):
            self.assertTrue((await self.post("file", id=11))["ok"])
            self.assertEqual((await self.post("file", id=11))["error"], "big")
        self.assertTrue((await self.post("to-chat", id=11))["ok"])
        self.bot.send_video.assert_awaited_with(5, "cl ip", caption="🖼 <b>Из альбома</b>", parse_mode="HTML",
                                                supports_streaming=True)

    async def test_hist_del_and_src(self):
        await self.post("hist-del", id=11, user_id=42)
        self.pool.execute.assert_awaited_once_with("DELETE FROM gen_history WHERE id=$1 AND user_id=$2", 11, 5)
        self.pool.fetchval.return_value = None
        self.assertEqual((await self.post("hist-src", id=11))["error"], "nosrc")
        self.pool.fetchval.return_value = "doc"
        self.bot.download_file.return_value = io.BytesIO(PHOTO)
        response = await self.post("hist-src", id=11, user_id=42)
        query, record, uid = self.pool.fetchval.await_args.args
        self.assertIn("id=$1 AND user_id=$2 AND kind='image'", query)
        self.assertEqual((record, uid), (11, 5))
        self.assertEqual(common._GENIMG_CACHE[response["token"]], (PHOTO, "image/png"))

