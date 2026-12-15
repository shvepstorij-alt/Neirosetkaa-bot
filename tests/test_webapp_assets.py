import os
import re
import unittest
from unittest import mock

from aiohttp import web
from aiohttp.test_utils import AioHTTPTestCase

os.environ.setdefault("BOT_TOKEN", "123:test")
os.environ.setdefault("WEBAPP_BASE_URL", "https://bot.example")
with mock.patch.dict('sys.modules', asyncpg=mock.Mock(), anthropic=mock.Mock()):
    import common

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class WebappAssetsTest(AioHTTPTestCase):
    async def get_application(self):
        app = web.Application()
        app.router.add_get("/webapp/assets/{name}", common.webapp_asset_handler)
        return app

    async def test_every_referenced_asset_is_served(self):
        names = set()
        for fn in ("shop_webapp.html", "admin_webapp.html"):
            with open(os.path.join(BASE, fn), encoding="utf-8") as f:
                names |= set(re.findall(r"/webapp/assets/([a-f0-9]{12}\.\w+)", f.read()))
        self.assertTrue(names)
        for name in names:
            resp = await self.client.get("/webapp/assets/" + name)
            self.assertEqual(resp.status, 200, name)
            self.assertIn("immutable", resp.headers.get("Cache-Control", ""))
            self.assertTrue(len(await resp.read()) > 0)

    async def test_rejects_traversal_and_unknown_names(self):
        for bad in ("..%2Fcommon.py", "common.py", "abc.webp", "0123456789ab.py",
                    "0123456789ab.webp", "%2e%2e%2f.env"):
            resp = await self.client.get("/webapp/assets/" + bad)
            self.assertEqual(resp.status, 404, bad)


if __name__ == "__main__":
    unittest.main()
