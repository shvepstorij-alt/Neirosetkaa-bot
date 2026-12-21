# -*- coding: utf-8 -*-
"""Старые кнопки консультанта больше не вызывают Claude.

Каталог и кнопка «Написать Александру» остаются. Продажа и активация
подписок Claude живут в handlers_claude.py и сюда не входят.
"""
from section_cover import show_section
from aiogram import F
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Message

from common import CONSULT_MOVED_TEXT, _assistant_off_kb
from config import dp
from states import ChatState


async def _show_moved(message):
    await show_section(message, "chat", CONSULT_MOVED_TEXT, _assistant_off_kb(), edit=True)


@dp.callback_query(F.data == "menu_chat")
async def menu_chat(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    await _show_moved(cb.message)
    await cb.answer()


@dp.callback_query(F.data == "chat_presets_again")
async def chat_presets_again(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    await _show_moved(cb.message)
    await cb.answer()


@dp.callback_query(F.data == "chat_free_question")
async def chat_free_question(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    await _show_moved(cb.message)
    await cb.answer()


@dp.callback_query(F.data.startswith("chat_preset:"))
async def chat_preset_handler(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    await _show_moved(cb.message)
    await cb.answer()


@dp.callback_query(F.data == "help_choose")
async def help_choose(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    await _show_moved(cb.message)
    await cb.answer()


@dp.message(ChatState.chatting, ~F.text.startswith("/"))
async def chat_message(message: Message, state: FSMContext):
    if not message.text or message.text.startswith("/"):
        return
    await state.clear()
    await show_section(message, "chat", CONSULT_MOVED_TEXT, _assistant_off_kb())
