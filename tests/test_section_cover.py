import os
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.base import StorageKey
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import FSInputFile, InputMediaPhoto, InlineKeyboardButton, InlineKeyboardMarkup

os.environ.setdefault("BOT_TOKEN", "123:test")
with patch.dict("sys.modules", asyncpg=Mock(), anthropic=Mock()):
    import common
    import config
    import gen_errors
    import handlers_chat
    import handlers_generation
    import handlers_shop
    import keyboards
    import section_cover as cover


def message(photo=False):
    return SimpleNamespace(
        photo=[SimpleNamespace(file_id="old")] if photo else None,
        delete=AsyncMock(), answer=AsyncMock(), edit_text=AsyncMock(),
        answer_photo=AsyncMock(return_value=SimpleNamespace(photo=[SimpleNamespace(file_id="new")])),
        edit_media=AsyncMock(return_value=SimpleNamespace(photo=[SimpleNamespace(file_id="edited")])),
    )


class CoverTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(patch.dict(cover._file_ids, clear=True))
        self.exists = self.enterContext(patch.object(Path, "is_file", return_value=True))
        self.kb = keyboards.kb_generations()

    async def test_photo_edit_and_reuse(self):
        msg = message(True)
        await cover.show_section(msg, "gen", "<b>Фото</b>", self.kb, edit=True)
        media = msg.edit_media.await_args.kwargs["media"]
        self.assertIsInstance(media, InputMediaPhoto)
        self.assertIsInstance(media.media, FSInputFile)
        self.assertEqual((media.caption, media.parse_mode), ("<b>Фото</b>", "HTML"))
        msg.delete.assert_not_awaited()
        await cover.show_section(msg, "gen", "Фото", self.kb)
        self.assertEqual(msg.answer_photo.await_args.kwargs["photo"], "edited")
        msg.delete.assert_not_awaited()

    async def test_text_to_photo_even_if_delete_fails(self):
        msg = message()
        msg.delete.side_effect = RuntimeError("too old")
        await cover.show_section(msg, "shop", "Магазин", self.kb, edit=True)
        msg.delete.assert_awaited_once()
        self.assertEqual(msg.answer_photo.await_args.kwargs["caption"], "Магазин")
        self.assertEqual(cover._file_ids["shop"], "new")

    async def test_missing_cover(self):
        self.exists.return_value = False
        msg = message()
        await cover.show_section(msg, "start", "Привет", self.kb)
        msg.answer_photo.assert_not_awaited()
        self.assertEqual(msg.answer.await_args.args[0], "Привет")
        self.assertEqual(msg.answer.await_args.kwargs["parse_mode"], "HTML")

    async def test_long_caption_keeps_all_text_and_navigation(self):
        msg = message(True)
        text = "<b>" + "я" * 1025 + "</b>"
        await cover.show_section(msg, "profile", text, self.kb, edit=True)
        msg.answer_photo.assert_not_awaited()
        msg.edit_media.assert_not_awaited()
        msg.edit_text.assert_not_awaited()
        self.assertEqual(msg.answer.await_args.args[0], text)
        self.assertEqual(msg.answer.await_args.kwargs["reply_markup"], self.kb)

    async def test_rejected_media(self):
        msg = message(True)
        cover._file_ids["chat"] = "stale"
        msg.edit_media.side_effect = RuntimeError("invalid file")
        with self.assertLogs(level="WARNING"):
            await cover.show_section(msg, "chat", "Текст", self.kb, edit=True)
        self.assertNotIn("chat", cover._file_ids)
        msg.answer.assert_awaited_once()
        msg.edit_text.assert_not_awaited()

    async def test_profile_error_is_private(self):
        msg = message()
        with patch.object(common, "ensure_user", side_effect=RuntimeError("db-detail")), \
                self.assertLogs(level="ERROR") as log:
            await common._show_profile(msg, SimpleNamespace(id=123))
        self.assertIn("db-detail", str(log.output))
        text = msg.answer.await_args.args[0]
        self.assertNotIn("db-detail", text)
        self.assertIn(cover.RETRY_ADVICE, text)

    async def test_question_can_return_home(self):
        msg = message(True)
        await handlers_chat._show_moved(msg)
        args = msg.edit_media.await_args.kwargs
        self.assertIn("<blockquote>", args["media"].caption)
        last = args["reply_markup"].inline_keyboard[-1][0]
        self.assertEqual((last.text, last.callback_data), ("‹ Главное меню", "back_main"))

    async def test_promo_edits_and_falls_back(self):
        msg = message()
        cb = SimpleNamespace(message=msg, data="promo_apply:p15", answer=AsyncMock())
        await handlers_shop.promo_apply(cb, AsyncMock())
        msg.answer.assert_not_awaited()
        self.assertEqual(msg.edit_text.await_args.kwargs["reply_markup"].inline_keyboard[0][0].text,
                         "Отмена")
        msg.edit_text.side_effect = RuntimeError("too old")
        await handlers_shop.promo_apply(cb, AsyncMock())
        msg.answer.assert_awaited_once()

    async def test_cancel_promo_stops_waiting_and_preserves_other_data(self):
        state = FSMContext(storage=MemoryStorage(), key=StorageKey(bot_id=1, chat_id=42, user_id=42))
        await state.update_data(saved="keep")
        cb = SimpleNamespace(message=message(), answer=AsyncMock(), from_user=SimpleNamespace(id=42))
        with patch.multiple(handlers_shop, check_not_blocked=AsyncMock(return_value=True),
                            get_coins=AsyncMock(return_value=0), shop_price_for=AsyncMock(return_value=100)):
            for action, start, cancel in (
                    ("promo_apply:p15", handlers_shop.promo_apply, handlers_shop.buy_pack),
                    ("shop_promo_apply:chatgpt:0", handlers_shop.shop_promo_apply, handlers_shop.shop_confirm)):
                cb.data = action
                await start(cb, state)
                self.assertTrue((await state.get_state()).endswith(":waiting_code"))
                cb.data = cb.message.edit_text.await_args.kwargs["reply_markup"].inline_keyboard[0][0].callback_data
                await cancel(cb, state)
                self.assertIsNone(await state.get_state())
                self.assertEqual((await state.get_data())["saved"], "keep")

    async def test_upscale_without_credits_answers_under_preview(self):
        msg = message(True)
        msg.reply_markup = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="В избранное", callback_data="fav_save")]])
        cb = SimpleNamespace(message=msg, answer=AsyncMock(), from_user=SimpleNamespace(id=42))
        with patch.object(handlers_generation, "get_credits", AsyncMock(return_value=0)):
            await handlers_generation.menu_upscale(cb, AsyncMock())
        msg.edit_text.assert_not_awaited()
        msg.delete.assert_not_awaited()
        self.assertIn("Недостаточно кредитов", msg.answer.await_args.args[0])
        self.assertEqual(msg.answer.await_args.kwargs["reply_markup"].inline_keyboard[0][0].callback_data, "menu_buy")

    async def test_credit_false_requires_paid_in_database_and_keeps_retry_on_errors(self):
        order = dict(status="pending", user_id=42, credits=15, amount_rub=100)
        link = InlineKeyboardButton(text="СБП", url="https://example.org/pay")
        for amount, status, expected in ((100, "paid", "уже зачислена"),
                                         (90, "pending", "меньше суммы счёта"),
                                         (100, "pending", "Не удалось подтвердить зачисление")):
            msg = message()
            msg.reply_markup = InlineKeyboardMarkup(inline_keyboard=[[link]])
            cb = SimpleNamespace(message=msg, data="check_pay:123", answer=AsyncMock(),
                                 from_user=SimpleNamespace(id=42))
            checked = dict(status="paid", amount=amount)
            with patch.multiple(handlers_shop, fk_get_order=AsyncMock(side_effect=[order, dict(order, status=status)]),
                                fk_check_order_status=AsyncMock(return_value=checked),
                                fk_credit_paid_order=AsyncMock(return_value=False), get_credits=AsyncMock(return_value=15)):
                await handlers_shop.check_pay_handler(cb)
                self.assertEqual(handlers_shop.fk_credit_paid_order.await_args.kwargs["checked"], checked)
            args = msg.edit_text.await_args
            self.assertIn(expected, args.args[0])
            if status != "paid":
                self.assertNotIn("уже зачислена", args.args[0])
                self.assertIn("Не плати повторно", args.args[0])
                buttons = [b for row in args.kwargs["reply_markup"].inline_keyboard for b in row]
                self.assertIn(link, buttons)
                self.assertIn("check_pay:123", [b.callback_data for b in buttons])

    async def test_pending_payment_keeps_original_link(self):
        msg = message()
        link = InlineKeyboardButton(text="СБП", url="https://example.org/pay")
        msg.reply_markup = InlineKeyboardMarkup(inline_keyboard=[[link]])
        cb = SimpleNamespace(message=msg, data="check_pay:123", answer=AsyncMock(),
                             from_user=SimpleNamespace(id=42))
        order = {"status": "pending", "user_id": 42}
        with patch.object(handlers_shop, "fk_get_order", AsyncMock(return_value=order)), \
                patch.object(handlers_shop, "fk_check_order_status", AsyncMock(return_value={"status": "new"})):
            await handlers_shop.check_pay_handler(cb)
        msg.answer.assert_not_awaited()
        msg.edit_text.assert_awaited_once()
        args = msg.edit_text.await_args
        self.assertIn("<code>123</code>", args.args[0])
        self.assertEqual(args.kwargs["reply_markup"].inline_keyboard[0][0], link)

    async def test_generated_preview_survives_navigation(self):
        msg = message(True)
        msg.reply_markup = keyboards.kb_after("image", "nb_2")
        await cover.show_text(msg, "Пакеты")
        msg.delete.assert_not_awaited()
        msg.answer.assert_awaited_once()

    def test_generation_error_preserves_advice_and_hides_details(self):
        exc = gen_errors.safety_error("A & B", raw="internal detail")
        self.assertIn("<blockquote>", exc.client)
        self.assertIn(exc.hint, exc.client)
        self.assertIn("A &amp; B", exc.client)
        self.assertNotIn("internal detail", exc.client)
        legacy = config.client_error_text(ValueError("Ошибка параметров: internal detail"))
        self.assertNotIn("internal detail", legacy)
        self.assertIn("<blockquote>", legacy)
