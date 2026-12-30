"""Скачивание больших роликов: адрес поставщика, заголовки, отдача по частям."""
import unittest
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

import gen_files

BODY = bytes(range(256)) * 4000


class Files(unittest.IsolatedAsyncioTestCase):
    def test_only_supplier_hosts(self):
        for url, ok in (("https://v3b.fal.media/a.mp4", True), ("https://fal.media/a", True), ("http://fal.media/a", False),
                        ("https://fal.media.evil.com/a", False), ("https://evilfal.media/a", False), ("https://127.0.0.1/", False)):
            self.assertEqual(gen_files._allowed(url), ok, url)

    def test_headers(self):
        self.assertIn("inline", gen_files.download_headers(NS(query={}), "a.mp4")["Content-Disposition"])
        head = gen_files.download_headers(NS(query={"dl": "1"}), "a.mp4")
        self.assertIn("attachment", head["Content-Disposition"])
        self.assertEqual(head["Access-Control-Allow-Origin"], "https://web.telegram.org")

    async def test_source_is_kept_per_task(self):
        pool = AsyncMock()
        with patch.object(gen_files, "get_pool", AsyncMock(return_value=pool)):
            box = gen_files.track()
            gen_files.note("https://v3b.fal.media/a.mp4")
            await gen_files.remember("fid", box)
            self.assertEqual(pool.execute.await_args_list[1].args[1:], ("fid", "https://v3b.fal.media/a.mp4"))
            pool.execute.reset_mock()
            await gen_files.remember("fid", gen_files.track())
            pool.execute.assert_not_awaited()
            pool.execute.side_effect = RuntimeError
            await gen_files.remember("fid", box)      # сбой базы не ломает выдачу

    async def test_stream_full_and_range(self):
        async def origin(request):
            rng = request.http_range
            if rng.start is None:
                return web.Response(body=BODY)
            part = BODY[rng.start:rng.stop]
            return web.Response(status=206, body=part, headers={
                "Content-Range": f"bytes {rng.start}-{rng.start + len(part) - 1}/{len(BODY)}"})
        up = web.Application()
        up.router.add_get("/v", origin)
        async with TestServer(up) as server:
            app = web.Application()
            app.router.add_get("/f", lambda r: gen_files.stream(str(server.make_url("/v")), r))
            app.router.add_get("/bad", lambda r: gen_files.stream(str(server.make_url("/none")), r))
            async with TestClient(TestServer(app)) as client:
                full = await client.get("/f?dl=1")
                self.assertEqual((full.status, await full.read()), (200, BODY))
                self.assertIn("attachment", full.headers["Content-Disposition"])
                part = await client.get("/f", headers={"Range": "bytes=10-19"})
                self.assertEqual((part.status, await part.read()), (206, BODY[10:20]))
                self.assertEqual(part.headers["Content-Range"], f"bytes 10-19/{len(BODY)}")
                self.assertEqual((await client.get("/bad")).status, 404)
