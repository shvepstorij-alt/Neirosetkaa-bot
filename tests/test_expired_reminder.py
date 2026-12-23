"""Подписка закончилась: текст, выключатель, повторная проверка продления перед отправкой."""
import asyncio
import os
import unittest
from datetime import datetime
from unittest.mock import AsyncMock, Mock, patch

import aiogram.exceptions  # noqa: F401
import aiohttp  # noqa: F401

os.environ.setdefault("BOT_TOKEN", "123:test")
with patch.dict("sys.modules", asyncpg=Mock(), anthropic=Mock()):
    import expired_reminder as er

SUB = dict(id=5, user_id=7, service_key="chatgpt", service_name="ChatGPT", plan_name="Plus",
           expires_at=datetime(2026, 12, 21))


class Expired(unittest.TestCase):
    def test_build(self):
        text, kb = er.build(SUB)
        self.assertIn("ChatGPT Plus", text)
        self.assertIn("21.12.2026", text)
        data = [b.callback_data for r in kb.inline_keyboard for b in r if b.callback_data]
        self.assertEqual(data, ["shop_renew:chatgpt", "exp:stop:5"])
        self.assertIn("&lt;b", er.build({**SUB, "service_name": "<b>x"})[0])

    def _run(self, on="1", quiet=False, sub=SUB):
        pool = Mock(fetch=AsyncMock(return_value=[{"sub_id": 5}]), fetchrow=AsyncMock(return_value=sub))
        send = AsyncMock()
        with patch.object(er, "get_setting", AsyncMock(side_effect=lambda k, d="": {er.ON: on}.get(k, d))), \
                patch.object(er, "quiet", return_value=quiet), patch.object(er, "bot", Mock(send_message=send)), \
                patch.object(er.asyncio, "sleep", AsyncMock()):
            return asyncio.run(er.run_once(pool)), send.await_count

    def test_run(self):
        self.assertEqual(self._run(), (1, 1))
        self.assertEqual(self._run(on="0"), (0, 0))
        self.assertEqual(self._run(quiet=True), (0, 0))
        self.assertEqual(self._run(sub=None), (0, 0))     # продлил между отбором и отправкой


if __name__ == "__main__":
    unittest.main()
