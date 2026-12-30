"""Ролик больше лимита Telegram сжимается сразу после скачивания, маленький не трогаем."""
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import generation_api as api


class LargeVideo(unittest.IsolatedAsyncioTestCase):
    async def load(self, body, small, kind="video"):
        answer = MagicMock(status=200, read=AsyncMock(return_value=body))
        session = MagicMock()
        session.get.return_value.__aenter__ = AsyncMock(return_value=answer)
        client = MagicMock()
        client.return_value.__aenter__ = AsyncMock(return_value=session)
        with patch.object(api.aiohttp, "ClientSession", client), patch.object(api, "TELEGRAM_VIDEO_MAX", 100), \
                patch.object(api, "compress_video", AsyncMock(return_value=small)) as squeeze:
            out = await api._fal_download("https://x.test/v", model_name="M", model_id="m", kind=kind, min_bytes=10)
        return out, squeeze.await_count

    async def test_only_large_video_is_compressed(self):
        self.assertEqual(await self.load(b"a" * 200, b"b" * 90), (b"b" * 90, 1))
        self.assertEqual(await self.load(b"a" * 100, b"b"), (b"a" * 100, 0))
        self.assertEqual(await self.load(b"a" * 200, b"b" * 90, "image"), (b"a" * 200, 0))

    async def test_broken_compression_keeps_original(self):
        self.assertEqual((await self.load(b"a" * 200, b""))[0], b"a" * 200)
        self.assertEqual((await self.load(b"a" * 200, b"a" * 200))[0], b"a" * 200)
