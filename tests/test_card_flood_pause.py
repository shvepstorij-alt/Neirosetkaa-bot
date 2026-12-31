"""Карточки заказов ждут, когда Telegram просит подождать, а не стучатся дальше."""
import asyncio
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from aiogram.exceptions import TelegramRetryAfter

import db
import service_order_card as card


class Pause(unittest.IsolatedAsyncioTestCase):
    async def run_loop(self, error):
        conn = MagicMock(fetch=AsyncMock(return_value=[{"order_id": "a"}, {"order_id": "b"}]))
        pool = MagicMock()
        pool.acquire.return_value.__aenter__ = AsyncMock(return_value=conn)
        pool.acquire.return_value.__aexit__ = AsyncMock(return_value=False)
        sleeps = []

        async def sleep(seconds):
            sleeps.append(seconds)
            if seconds == 30:
                raise asyncio.CancelledError
        update = AsyncMock(side_effect=error)
        with patch.object(card, "initialize", AsyncMock()), patch.object(card, "update", update), \
                patch.object(db, "get_pool", AsyncMock(return_value=pool)), patch.object(card.asyncio, "sleep", sleep):
            with self.assertRaises(asyncio.CancelledError):
                await card.loop()
        return update.await_count, sleeps

    async def test_flood_stops_the_round_and_waits(self):
        flood = TelegramRetryAfter(method=MagicMock(), message="flood", retry_after=117)
        self.assertEqual(await self.run_loop(flood), (1, [117, 30]))

    async def test_other_error_does_not_stop_the_round(self):
        self.assertEqual(await self.run_loop(RuntimeError("x")), (2, [30]))
