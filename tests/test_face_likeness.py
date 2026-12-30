"""Сходство лица в трендах: крупный план вторым снимком (30.12.2026)."""
import io
import os
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

import cv2  # noqa: F401  до patch.dict(sys.modules) в соседних тестах: второй раз не загрузится
from PIL import Image

os.environ.setdefault("BOT_TOKEN", "123:test")
with patch.dict("sys.modules", asyncpg=Mock(), anthropic=Mock()):
    import gen_errors
    import gen_tools as gen

BY_ID = {t["id"]: t for t in gen.TRENDS}


def blank():
    out = io.BytesIO()
    Image.new("RGB", (600, 800), "grey").save(out, "JPEG")
    return out.getvalue()


class Likeness(unittest.IsolatedAsyncioTestCase):
    async def shot(self, trend, face):
        with patch.object(gen, "_face_crop", return_value=face), \
                patch.object(gen, "_gemini", AsyncMock(return_value=b"image")) as call:
            await gen.run_trend_photo(b"photo", trend)
        return call.await_args.args

    async def test_every_realistic_trend_gets_the_close_up(self):
        for trend in gen.TRENDS:
            if trend["kind"] != "photo":
                continue
            photos, prompt, aspect = await self.shot(trend, b"face")
            drawn = trend["id"] in gen._DRAWN
            self.assertEqual(photos, [b"photo"] if drawn else [b"photo", b"face"], trend["id"])
            self.assertEqual("Image 2" in prompt, not drawn, trend["id"])
            self.assertNotEqual(gen._IDENTITY in prompt, not drawn, trend["id"])
            self.assertEqual(aspect, "3:4")

    async def test_without_a_clear_face_the_old_way_works(self):
        self.assertEqual(await self.shot(BY_ID["noir"], None), ([b"photo"], BY_ID["noir"]["prompt"], "3:4"))

    async def test_video_first_frame_uses_it_too(self):
        trend = BY_ID["greeting"]
        with patch.object(gen, "_face_crop", return_value=b"face"), \
                patch.object(gen, "_gemini", AsyncMock(return_value=b"image")) as call:
            await gen._portrait(b"photo", trend, trend["frame"], "9:16", "1K")
        photos, prompt, *rest = call.await_args.args
        self.assertEqual((photos, rest), ([b"photo", b"face"], ["9:16", "1K"]))
        self.assertNotIn(gen._IDENTITY, prompt)

    def test_drawn_ids_exist_and_model_is_shipped(self):
        self.assertLessEqual(gen._DRAWN, set(BY_ID))
        self.assertGreater(Path(gen._FACE_MODEL).stat().st_size, 200_000)

    def test_no_face_or_broken_file(self):
        self.assertIsNone(gen._face_crop(b"not an image"))
        self.assertIsNone(gen._face_crop(blank()))

    def test_real_detector_on_a_portrait_two_people_and_a_rotated_phone_photo(self):
        samples = Path(__file__).resolve().parents[2] / "research" / "face_fix"
        if not (samples / "k.jpg").is_file():
            self.skipTest("нет локальных снимков")
        for name in "kl":
            crop = Image.open(io.BytesIO(gen._face_crop((samples / f"{name}.jpg").read_bytes())))
            self.assertEqual(max(crop.size), 768)
        one = Image.open(samples / "l.jpg")
        pair = Image.new("RGB", (one.width * 2, one.height))
        pair.paste(one, (0, 0)), pair.paste(one, (one.width, 0))
        out = io.BytesIO()
        pair.save(out, "JPEG")
        self.assertIsNone(gen._face_crop(out.getvalue()))
        exif = Image.Exif()
        exif[274] = 6
        out = io.BytesIO()
        one.rotate(90, expand=True).save(out, "JPEG", exif=exif)
        self.assertIsNotNone(gen._face_crop(out.getvalue()))


class EmptyBalance(unittest.TestCase):
    def test_client_is_not_told_to_wait_a_minute(self):
        error = gen_errors.google_http_error(402, '{"error":{"message":"Your prepayment credits are depleted"}}', "Nano Banana 3", "m")
        self.assertEqual(error.kind, "balance")
        self.assertNotIn("много запросов", str(error))
        self.assertEqual(gen_errors.google_http_error(429, "quota", "N", "m").kind, "rate")


if __name__ == "__main__":
    unittest.main()
