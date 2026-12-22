import datetime as dt
import json
import unittest
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from aiogram.exceptions import TelegramBadRequest
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

import gpt_order_card as cards


PROFILE = 'tg://user?id=123'
SITE = 'https://example.org'
MARKUP = InlineKeyboardMarkup(inline_keyboard=[
    [InlineKeyboardButton(text='Client', url=PROFILE),
     InlineKeyboardButton(text='Provider', url=SITE)],
])


def urls(call):
    rows = call.kwargs['reply_markup'].inline_keyboard
    return [button.url for row in rows for button in row if button.url]


class CardPrivacyTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.card = {}
        self.bot = AsyncMock()
        pool = Mock()
        pool.acquire.return_value = nullcontext(AsyncMock())
        config = SimpleNamespace(bot=self.bot, ADMIN_ID=1, _BOT_TZ=dt.timezone.utc, webapp_url=Mock())
        db = SimpleNamespace(get_pool=AsyncMock(return_value=pool))
        self.enterContext(patch.dict('sys.modules', config=config, db=db))

        async def snapshot(conn, oid):
            return dict(order=dict(order_id=oid, num=42), state='waiting', code='', card=self.card.copy())

        async def save(conn, key, value):
            self.assertEqual(key, cards.PREFIX + 'order')
            self.card = json.loads(value)

        self.enterContext(patch.object(cards, 'snapshot', snapshot))
        self.enterContext(patch.object(cards, 'save', save))
        self.enterContext(patch.object(cards, 'render', return_value='Card'))
        self.privacy = TelegramBadRequest(method=Mock(), message='Bad Request: BUTTON_USER_PRIVACY_RESTRICTED')

    async def test_edit_retries_and_worker_reuses_filtered_keyboard(self):
        self.card.update(message_id=9, actions=MARKUP.model_dump(exclude_none=True)['inline_keyboard'])
        edit = self.bot.edit_message_text
        edit.side_effect = [self.privacy, True]
        await cards.update('order')
        self.assertEqual([urls(call) for call in edit.await_args_list], [[PROFILE, SITE], [SITE]])
        self.assertTrue(self.card['no_user_link'])
        self.assertFalse(self.card['dirty'])
        await cards.update('order')
        self.assertEqual(edit.await_count, 2)
        self.bot.send_message.assert_not_awaited()

    async def test_send_retries_and_later_edits_skip_profile(self):
        send = self.bot.send_message
        send.side_effect = [self.privacy, SimpleNamespace(message_id=10)]
        await cards.update('order', reply_markup=MARKUP)
        self.assertEqual([urls(call) for call in send.await_args_list], [[PROFILE, SITE], [SITE]])
        self.assertTrue(self.card['no_user_link'])
        self.assertEqual(self.card['message_id'], 10)
        cards.render.return_value = 'Updated card'
        await cards.update('order', reply_markup=MARKUP)
        self.assertEqual(urls(self.bot.edit_message_text.await_args), [SITE])

    async def test_normal_edit_keeps_profile(self):
        self.card['message_id'] = 9
        await cards.update('order', reply_markup=MARKUP)
        self.bot.edit_message_text.assert_awaited_once()
        self.assertEqual(urls(self.bot.edit_message_text.await_args), [PROFILE, SITE])
        self.assertNotIn('no_user_link', self.card)
        self.assertFalse(self.card['dirty'])

    async def test_second_rejection_propagates_with_flag_saved(self):
        self.bot.send_message.side_effect = self.privacy
        with self.assertRaises(TelegramBadRequest):
            await cards.update('order', reply_markup=MARKUP)
        self.assertEqual(self.bot.send_message.await_count, 2)
        self.assertTrue(self.card['no_user_link'])
        self.assertTrue(self.card['dirty'])


class CardVersionAndFloodTests(unittest.IsolatedAsyncioTestCase):
    def test_signature_ignores_mini_app_version(self):
        from aiogram.types import WebAppInfo
        data = dict(order=dict(order_id='o', num=1), state='done', code='')

        def sig(ver):
            card = dict(token_key='abc')
            with patch.dict('sys.modules', config=SimpleNamespace(
                    webapp_url=lambda path, **q: f'https://x{path}?k={q["k"]}&v={ver}')):
                return cards._keyboard_and_signature(data, card, 'Card')

        kb1, new1, old1 = sig('111')
        kb2, new2, old2 = sig('222')
        self.assertEqual(new1, new2)
        self.assertNotEqual(old1, old2)
        web = [b.web_app.url for row in kb2.inline_keyboard for b in row if b.web_app]
        self.assertEqual(web, ['https://x/webapp/token?k=abc&v=222'])

    async def test_worker_pauses_on_flood_control(self):
        from aiogram.exceptions import TelegramRetryAfter
        conn = AsyncMock()
        conn.fetch.return_value = [{'order_id': 'a'}, {'order_id': 'b'}]
        pool = Mock()
        pool.acquire.return_value = nullcontext(conn)
        db = SimpleNamespace(get_pool=AsyncMock(return_value=pool))
        import asyncio
        for delay, expected in ((7, 7), (300, 300), (900, 600)):
            flood = TelegramRetryAfter(method=Mock(), message='Too Many Requests', retry_after=delay)
            sleeps = []

            async def fake_sleep(sec):
                sleeps.append(sec)
                if len(sleeps) >= 2:
                    raise asyncio.CancelledError

            with patch.dict('sys.modules', db=db), \
                    patch.object(cards, 'initialize', AsyncMock()), \
                    patch.object(cards, 'update', AsyncMock(side_effect=flood)) as upd, \
                    patch.object(cards.asyncio, 'sleep', fake_sleep):
                with self.assertRaises(asyncio.CancelledError):
                    await cards.loop()
            self.assertEqual(upd.await_count, 1)  # stopped the batch, did not hammer order 'b'
            self.assertEqual(sleeps, [expected, 30])
