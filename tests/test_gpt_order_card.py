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
