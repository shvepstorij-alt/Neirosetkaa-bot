"""Тренды и нейроинструменты в чате."""
import asyncio
import logging
import math
import secrets
from contextlib import suppress
from html import escape
from weakref import WeakValueDictionary

from aiogram import F
from aiogram.filters import StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    BufferedInputFile, CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup,
    InputMediaDocument, InputMediaPhoto, Message,
)

import common
import config
import db
import gen_caption
import gen_tools as tools
import generation_api as api
from config import dp
from gen_errors import GenError
from section_cover import show_section, show_text


class ToolState(StatesGroup):
    photos = State()
    style = State()
    aspect = State()
    length = State()
    prompt = State()
    title = State()
    benefits = State()
    audio = State()
    video = State()
    consent = State()
    confirm = State()


_TRENDS = {t["id"]: t for t in tools.TRENDS}
_CONSENT = {"tool_talk", "tool_recast"}
_VIDEO = _CONSENT | {"tool_trend_video"}
_LIMITS = {"tool_multi": (2, 5), "tool_photoshoot": (1, 3)}
_INPUT_LIMIT = 20 * 1024**2
_VIDEO_LIMIT = 48 * 1024**2
_PHOTO_HINT = "Пришли фото картинкой или файлом JPG, PNG или WebP до 20 МБ."
_RIGHTS = "Используй свои фото и видео или материалы с согласия человека."
_locks = WeakValueDictionary()


def _lock(state):
    # В одном альбоме Telegram присылает отдельный update на каждый кадр.
    return _locks.setdefault(state.key, asyncio.Lock())


def _btn(text, data):
    return InlineKeyboardButton(text=text, callback_data=data)


def _kb(*rows):
    return InlineKeyboardMarkup(inline_keyboard=[
        *rows, [_btn("🏠 Главное меню", "back_main")],
    ])


def _pairs(buttons):
    return [buttons[i:i + 2] for i in range(0, len(buttons), 2)]


def _after(data):
    return _kb([_btn("🔄 Ещё раз", "tl:again:" + data.get("trend", data["key"]))],
               [_btn("💳 Купить кредиты", "menu_buy")])


def _price(key):
    unit = config.GEN_TOOLS[key]["unit"]
    cost = tools.tool_cost(key, 1)
    price = f"от {cost} кр/сек" if unit == "sec" else f"от {cost} кр" if key == "tool_trend_video" else f"{cost} кр"
    return price + (" · тест" if key in config.DISABLED_MODELS else "")


def _menu(section, uid, balance):
    trends = section == "trends"
    title = "🔥 Тренды" if trends else "🧰 Нейроинструменты"
    lines = [f"<b>{title}</b> · баланс: <b>{balance} кр</b>"]
    rows = []
    if trends:
        for kind, label in (("photo", "📷 Фото"), ("video", "🎬 Видео · 5, 10 или 15 сек")):
            key = "tool_trend_" + kind
            if tools.tool_visible(key, uid):
                lines.append(f"{label} — {_price(key)}")
                prefix = "🎬 " if kind == "video" else ""
                rows.extend(_pairs([
                    _btn(f"{prefix}{t['emoji']} {t['title']}", "tl:pick:" + t["id"])
                    for t in tools.TRENDS if t["kind"] == kind
                ]))
    else:
        for key, tool in config.GEN_TOOLS.items():
            if not key.startswith("tool_trend_") and tools.tool_visible(key, uid):
                rows.append([_btn(f"{tool['name']} · {_price(key)}", "tl:pick:" + key)])
    if not rows:
        lines.append("Скоро здесь появятся новые возможности ✨")
    else:
        lines.append("Выбери шаблон 👇" if trends else "Выбери инструмент 👇")
    return "\n\n".join(lines), _kb(*rows, [_btn("⬅️ Генерации", "menu_gen")])


async def _open(cb, state, section):
    await cb.answer()
    async with _lock(state):
        await state.clear()
        uid = cb.from_user.id
        text, kb = _menu(section, uid, await db.get_credits(uid))
        await show_section(cb.message, section, text, kb, edit=True)


@dp.callback_query(StateFilter(None, ToolState), F.data == "menu_trends")
async def menu_trends(cb: CallbackQuery, state: FSMContext):
    await _open(cb, state, "trends")


@dp.callback_query(StateFilter(None, ToolState), F.data == "menu_tools")
async def menu_tools(cb: CallbackQuery, state: FSMContext):
    await _open(cb, state, "tools")


def _name(data):
    if "trend" in data:
        trend = _TRENDS[data["trend"]]
        return f"{trend['emoji']} {trend['title']}"
    return config.GEN_TOOLS[data["key"]]["name"]


def _photo_step(data):
    key = data["key"]
    text = f"<b>{_name(data)}</b> · {_price(key)}\n{config.GEN_TOOLS[key]['desc']}\n\n"
    if key in _CONSENT:
        text += _RIGHTS + "\n\n"
    if key in _LIMITS:
        low, high = _LIMITS[key]
        text += (f"Пришли {low}–{high} фото по одному или альбомом, затем нажми «Готово».\n"
                 f"JPG, PNG или WebP до 20 МБ. Получено: {len(data['photos'])}/{high}.")
        return text, _kb([_btn("✅ Готово", "tl:done:" + data["id"])])
    return text + _PHOTO_HINT, _kb()


@dp.callback_query(StateFilter(None, ToolState), F.data.regexp(r"^tl:(pick|again):"))
async def choose_tool(cb: CallbackQuery, state: FSMContext):
    _, action, code = cb.data.split(":", 2)
    trend = _TRENDS.get(code)
    key = "tool_trend_" + trend["kind"] if trend else code
    if (not trend and key.startswith("tool_trend_")) or not tools.tool_visible(key, cb.from_user.id):
        return await cb.answer("Сейчас недоступно. Выбери другой вариант.", show_alert=True)
    await cb.answer()
    async with _lock(state):
        data = {"key": key, "id": secrets.token_hex(6), "photos": {}}
        if trend:
            data["trend"] = code
        await state.set_data(data)
        await state.set_state(ToolState.photos)
        text, kb = _photo_step(data)
        sent = await show_text(cb.message, text, edit=action == "pick", reply_markup=kb)
        await state.update_data(screen=sent.message_id)


def _confirmation(data, cost):
    key = data["key"]
    lines = [f"<b>{_name(data)}</b>"]
    if key in _LIMITS:
        lines.append(f"Фото: {len(data['photos'])}")
    if "style" in data:
        lines.append(f"Стиль: {tools.PHOTOSHOOT_STYLES[data['style']][0]} · 4 кадра")
    if "aspect" in data:
        lines.append(f"Формат: {data['aspect']} · {data.get('seconds', 5)} сек")
    elif "seconds" in data:
        lines.append(f"{math.ceil(data['seconds'])} сек × {tools.tool_cost(key, 1)} кр")
    if "title" in data:
        lines.append(escape(data["title"], quote=False))
        lines.extend("• " + escape(b[:35], quote=False) + ("…" if len(b) > 35 else "")
                     for b in data["benefits"])
    if "prompt" in data:
        prompt = data["prompt"]
        lines.append(escape(prompt[:150], quote=False) + ("…" if len(prompt) > 150 else ""))
    lines.append(f"\nСпишу <b>{cost} кр</b>. Запускаем?")
    return "\n".join(lines), _kb([_btn(f"🚀 Запустить · {cost} кр", "tl:go:" + data["id"])])


async def _confirm(msg, state, *, edit=False, changed=False):
    data = await state.get_data()
    key = data["key"]
    if key in _CONSENT and not data.get("consent"):
        await state.set_state(ToolState.consent)
        text = _RIGHTS + "\n\nПодтверди, что у тебя есть согласие."
        kb = _kb([_btn("✅ Есть согласие человека", "tl:consent:" + data["id"])])
    else:
        price = tools.tool_cost(key, data.get("seconds", 0))
        data = await state.update_data(price=price, id=secrets.token_hex(6))
        await state.set_state(ToolState.confirm)
        text, kb = _confirmation(data, price)
        if changed:
            text = "Цена изменилась. Проверь новую сумму.\n\n" + text
    await show_text(msg, text, edit=edit, reply_markup=kb)


async def _photo(msg, state, data):
    key = data["key"]
    file = msg.photo[-1] if msg.photo else msg.document
    if not file or (not msg.photo and file.mime_type not in ("image/jpeg", "image/png", "image/webp")):
        return await msg.answer(_PHOTO_HINT, reply_markup=_photo_step(data)[1])
    if (file.file_size or 0) > _INPUT_LIMIT:
        return await msg.answer("Фото больше 20 МБ. " + _PHOTO_HINT, reply_markup=_photo_step(data)[1])
    photos = data["photos"]
    if str(msg.message_id) in photos:
        return
    if len(photos) >= _LIMITS.get(key, (1, 1))[1]:
        return await msg.answer("Фото уже достаточно. Нажми «Готово».", reply_markup=_photo_step(data)[1])
    photos[str(msg.message_id)] = file.file_id
    data = await state.update_data(photos=photos)
    if key in _LIMITS:
        text, kb = _photo_step(data)
        if data.get("screen"):
            try:
                return await msg.bot.edit_message_text(text=text, chat_id=msg.chat.id,
                                                       message_id=data["screen"],
                                                       parse_mode="HTML", reply_markup=kb)
            except Exception:
                logging.debug("Не удалось обновить счётчик альбома", exc_info=True)
        sent = await msg.answer(text, parse_mode="HTML", reply_markup=kb)
        await state.update_data(screen=sent.message_id)
        return

    if key == "tool_trend_video":
        await state.set_state(ToolState.aspect)
        kb = _kb([_btn(a, f"tl:aspect:{data['id']}:{a}") for a in ("9:16", "16:9")])
        return await msg.answer("🎬 Выбери формат видео", reply_markup=kb)
    next_steps = {
        "tool_product": (ToolState.title, "Напиши заголовок карточки до 60 символов."),
        "tool_talk": (ToolState.audio, "🎙 Пришли голосовое или аудио от 2 до 60 секунд."),
        "tool_recast": (ToolState.video, "🎥 Пришли видео от 5 до 20 секунд, до 20 МБ."),
    }
    if key in next_steps:
        step, text = next_steps[key]
        await state.set_state(step)
        return await msg.answer(text, reply_markup=_kb())
    await _confirm(msg, state)


@dp.callback_query(StateFilter(ToolState), F.data.regexp(r"^tl:(done|style|aspect|length|skip|consent):"))
async def tool_step(cb: CallbackQuery, state: FSMContext):
    _, action, rest = cb.data.split(":", 2)
    token, _, value = rest.partition(":")
    async with _lock(state):
        data = await state.get_data()
        step = await state.get_state()
        key = data.get("key")
        if token != data.get("id") or not tools.tool_visible(key, cb.from_user.id):
            return await cb.answer("Кнопка устарела. Открой раздел заново.")
        if action == "done" and step == ToolState.photos and key in _LIMITS:
            if len(data["photos"]) < _LIMITS[key][0]:
                return await cb.answer(f"Пришли хотя бы {_LIMITS[key][0]} фото.", show_alert=True)
            await cb.answer()
            if key == "tool_multi":
                await state.set_state(ToolState.prompt)
                return await show_text(cb.message, "Опиши, как соединить фото в одном кадре.", reply_markup=_kb())
            await state.set_state(ToolState.style)
            buttons = [_btn(title, f"tl:style:{token}:{code}")
                       for code, (title, _) in tools.PHOTOSHOOT_STYLES.items()]
            return await show_text(cb.message, "📸 Выбери стиль фотосессии", reply_markup=_kb(*_pairs(buttons)))
        if action == "style" and step == ToolState.style and value in tools.PHOTOSHOOT_STYLES:
            await state.update_data(style=value)
        elif action == "aspect" and step == ToolState.aspect and value in ("9:16", "16:9"):
            await state.update_data(aspect=value)
            await state.set_state(ToolState.length)
            await cb.answer()
            return await show_text(cb.message, "⏱ Выбери длину ролика", edit=True, reply_markup=_kb(*[
                [_btn(f"{s} секунд · {tools.tool_cost(key, s)} кр", f"tl:length:{token}:{s}")]
                for s in tools.TREND_SECONDS]))
        elif action == "length" and step == ToolState.length and value in map(str, tools.TREND_SECONDS):
            await state.update_data(seconds=int(value))
        elif action == "skip" and step == ToolState.benefits:
            await state.update_data(benefits=[])
        elif action == "consent" and step == ToolState.consent and key in _CONSENT:
            await state.update_data(consent=True)
        else:
            return await cb.answer("Используй кнопки последнего сообщения.")
        await cb.answer()
        await _confirm(cb.message, state, edit=True)


async def _download(file_id):
    buf = await config.bot.download(file_id)
    return buf.read()


@dp.message(StateFilter(ToolState), ~F.text.startswith("/"))
async def tool_input(msg: Message, state: FSMContext):
    async with _lock(state):
        data = await state.get_data()
        step = await state.get_state()
        if step not in ToolState.__all_states_names__:
            return
        if not tools.tool_visible(data.get("key"), msg.from_user.id):
            return await msg.answer("Инструмент сейчас недоступен.", reply_markup=_kb())
        text = (msg.text or "").strip()
        if step == ToolState.photos:
            return await _photo(msg, state, data)
        if step == ToolState.prompt:
            valid, error = config.validate_gen_prompt(text)
            if not valid:
                return await msg.answer(error, reply_markup=_kb())
            await state.update_data(prompt=text)
        elif step == ToolState.title:
            if not 1 <= len(text) <= 60 or "\n" in text:
                return await msg.answer("Пришли заголовок одной строкой до 60 символов.", reply_markup=_kb())
            valid, error = config.validate_gen_prompt(text)
            if not valid:
                return await msg.answer(error, reply_markup=_kb())
            await state.update_data(title=text)
            await state.set_state(ToolState.benefits)
            return await msg.answer("Напиши до 3 преимуществ, каждое с новой строки.",
                                    reply_markup=_kb([_btn("Пропустить", "tl:skip:" + data["id"])]))
        elif step == ToolState.benefits:
            benefits = [b.strip() for b in text.splitlines() if b.strip()]
            if not 1 <= len(benefits) <= 3:
                return await msg.answer("Пришли от 1 до 3 строк или пропусти этот шаг.",
                                        reply_markup=_kb([_btn("Пропустить", "tl:skip:" + data["id"])]))
            valid, error = config.validate_gen_prompt("\n".join(benefits))
            if not valid:
                return await msg.answer(error, reply_markup=_kb())
            await state.update_data(benefits=benefits)
        elif step == ToolState.audio:
            audio = msg.voice or msg.audio
            if not audio or (audio.file_size or 0) > _INPUT_LIMIT:
                return await msg.answer("Пришли голосовое или аудио 2–60 сек до 20 МБ.", reply_markup=_kb())
            try:
                _, seconds = await tools.prepare_audio(await _download(audio.file_id))
            except GenError as exc:
                return await msg.answer(exc.client, parse_mode="HTML", reply_markup=_kb())
            except Exception:
                return await msg.answer("Не удалось загрузить аудио. Пришли его ещё раз.", reply_markup=_kb())
            if (await state.get_data()).get("id") != data["id"]:
                return  # За время конвертации пользователь мог выйти в главное меню.
            await state.update_data(audio=audio.file_id, seconds=seconds)
        elif step == ToolState.video:
            video = msg.video
            bad = "Пришли видео 5–20 сек до 20 МБ."
            if not video or video.duration > 21 or (video.file_size or 0) > _INPUT_LIMIT:
                return await msg.answer(bad, reply_markup=_kb())
            # Платим за секунды, поэтому длину меряем по самому файлу, а не по данным Telegram.
            try:
                seconds = await tools.video_seconds(await _download(video.file_id))
            except Exception:
                return await msg.answer("Не удалось прочитать видео. Пришли его ещё раз.", reply_markup=_kb())
            if (await state.get_data()).get("id") != data["id"]:
                return
            if not 4.5 <= seconds <= 20.5:
                return await msg.answer(bad, reply_markup=_kb())
            await state.update_data(video=video.file_id, seconds=min(20, seconds),
                                    mime=video.mime_type or "video/mp4")
        else:
            return await msg.answer("Выбери вариант кнопкой в предыдущем сообщении 👆", reply_markup=_kb())
        await _confirm(msg, state)


async def _generate(data, photos, media_url):
    key = data["key"]
    photo = photos[0]
    if key == "tool_trend_photo":
        return await tools.run_trend_photo(photo, tools.with_scene(_TRENDS[data["trend"]], data.get("scene")))
    if key == "tool_trend_video":
        return await tools.run_trend_video(photo, tools.with_scene(_TRENDS[data["trend"]], data.get("scene")),
                                           data["aspect"], data.get("seconds", 5))
    if key == "tool_multi":
        return await tools.run_multi(photos, data["prompt"])
    if key == "tool_product":
        return await tools.run_product(photo, data["title"], data["benefits"])
    if key == "tool_photoshoot":
        return await tools.run_photoshoot(photos, data["style"])
    if key == "tool_nobg":
        return await tools.run_nobg(photo)
    if key == "tool_talk":
        return await tools.run_talk(photo, media_url)
    if key == "tool_recast":
        return await tools.run_recast(photo, media_url)
    raise GenError("input", "Выбери инструмент заново.")


async def _media_url(data):
    if data["key"] == "tool_recast":
        return await common.tg_file_proxy_url(data["video"], data["mime"])
    if data["key"] == "tool_talk":
        # В FSM нет содержимого файлов. Повторно проверяем готовый MP3 до списания.
        mp3, seconds = await tools.prepare_audio(await _download(data["audio"]))
        if math.ceil(seconds) != math.ceil(data["seconds"]):
            raise GenError("input", "Длительность изменилась. Пришли аудио заново.")
        # file_id указывает на исходник, а модели передаём именно измеренный MP3.
        return tools.mp3_uri(mp3)
    return None


def _image_file(raw, number=1):
    suffix = api._mime_of(raw).split("/")[-1]
    return BufferedInputFile(raw, filename=f"photo_{number}.{suffix}")


async def _original(msg, result, video, caption, kb):
    """Успешный возврат означает, что у клиента уже есть результат."""
    if isinstance(result, list):
        if len(result) != 4:
            raise GenError("no_output", "Не удалось получить все четыре кадра.")
        documents = [InputMediaDocument(media=_image_file(raw, i))
                     for i, raw in enumerate(result, 1)]
        await common.safe_send_media(msg.answer_media_group, media=documents, op_name="tool_documents")
    elif video and len(result) > _VIDEO_LIMIT:
        compressed = await api.compress_video(result)
        preview = compressed if len(compressed) <= _VIDEO_LIMIT else None
        try:
            url = await api.upload_large_file(result, "original.mp4")
            if not url:
                raise GenError("provider", "Не удалось загрузить видео.")
            await msg.answer(f'📎 <a href="{escape(url)}">Скачать оригинал</a>\n{caption}',
                             parse_mode="HTML", reply_markup=None if preview else kb)
        except Exception:
            if not preview:
                raise
            await common.safe_send_media(msg.answer_document, BufferedInputFile(preview, "video.mp4"),
                                         caption="📎 Видео в сжатом виде", op_name="tool_compressed")
        return preview
    else:
        document = BufferedInputFile(result, "original.mp4") if video else _image_file(result)
        await common.safe_send_media(msg.answer_document, document, caption="📎 Оригинал без сжатия",
                                     op_name="tool_document")
    return result


async def _preview(msg, result, video, caption, kb):
    if isinstance(result, list):
        group = [InputMediaPhoto(media=_image_file(raw, i), caption=caption if i == 1 else None, parse_mode="HTML")
                 for i, raw in enumerate(result, 1)]
        await common.safe_send_media(msg.answer_media_group, media=group, op_name="tool_album")
        await msg.answer("✨ Все четыре кадра готовы!", reply_markup=kb)
    elif video:
        await common.safe_send_media(msg.answer_video, BufferedInputFile(result, "video.mp4"),
                                     supports_streaming=True, caption=caption, parse_mode="HTML", reply_markup=kb,
                                     op_name="tool_video")
    else:
        await common.safe_send_media(msg.answer_photo, _image_file(result), caption=caption, parse_mode="HTML",
                                     reply_markup=kb, op_name="tool_photo")


@dp.callback_query(ToolState.confirm, F.data.startswith("tl:go:"))
async def run_confirmed(cb: CallbackQuery, state: FSMContext):
    uid, msg = cb.from_user.id, cb.message
    token = cb.data.removeprefix("tl:go:")
    click = f"gen:tool:{uid}:{token}"
    if not common.try_acquire_click(click):
        return await cb.answer("⏳ Уже запускаю…")

    charged = active = delivered = False
    cost = 0
    wait = None
    data = {}
    key = ""
    context = f"Нейроинструменты uid={uid}"
    job = common._new_webgen_id()

    async def refund(reason="ошибка"):
        nonlocal charged
        if not charged or delivered:
            return ""
        charged = False
        # Возврат и закрытие задачи — одной транзакцией. Если база не ответила, задача
        # останется running и кредиты вернёт фоновый разбор (background.webgen_lost_jobs_loop).
        done = await db.webgen_job_finish_refund(job, reason[:200], uid, cost)
        return common.generation_refund_text(done)

    try:
        async with _lock(state):
            data = await state.get_data()
            key = data.get("key")
            if (await state.get_state() != ToolState.confirm or token != data.get("id")
                    or not data.get("photos") or not tools.tool_visible(key, uid)):
                return await cb.answer("Кнопка устарела. Открой раздел заново.", show_alert=True)
            if key in _CONSENT and data.get("consent") is not True:
                return await cb.answer("Сначала подтверди согласие человека.", show_alert=True)
            video = key in _VIDEO
            kind = "video" if video else "photo"
            await cb.answer()
            if not await common._check_can_generate(msg, uid, kind=kind):
                return
            balance = await db.get_credits(uid)
            price = tools.tool_cost(key, data.get("seconds", 0))
            if price != data.get("price"):
                return await _confirm(msg, state, edit=True, changed=True)
            if balance < price:
                return await msg.answer(f"💸 Нужно {price} кр, на балансе {balance} кр.",
                                        reply_markup=_kb([_btn("💳 Купить кредиты", "menu_buy")]))
            photos = [await _download(data["photos"][mid]) for mid in sorted(data["photos"], key=int)]
            media_url = await _media_url(data)
            # За время скачивания пользователь мог отменить заявку, а админ — изменить тариф.
            if (await state.get_data()).get("id") != token:
                return
            if not tools.tool_visible(key, uid):
                return await msg.answer("Инструмент сейчас недоступен.", reply_markup=_kb())
            cost = tools.tool_cost(key, data.get("seconds", 0))
            if cost != data.get("price"):
                return await _confirm(msg, state, edit=True, changed=True)
            if not await db.webgen_job_start(job, uid, "tg_tool", key, cost,
                                             params=data.get("trend", ""), worker=common._WORKER_ID):
                return await msg.answer("Не удалось списать кредиты. Проверь баланс.", reply_markup=_after(data))
            charged = True
            active = await common.mark_generation_active(uid, kind)
            if not active:
                notice = await refund("занято")
                return await msg.answer(f"⏳ Дождись завершения текущей генерации.\n{notice}", reply_markup=_kb())
            await state.clear()

        wait = await show_text(msg, f"⏳ {_name(data)}\nГотовлю результат…", reply_markup=None)
        result = await _generate(data, photos, media_url)
        left = await db.get_credits(uid)
        info = dict(gen_caption.tool_info(data), left=left, raw=result, video=video)
        caption = gen_caption.build(_name(data), cost, **info)
        kb = _after(data)
        preview = await _original(msg, result, video, caption, kb)
        delivered = True
        await db.webgen_job_finish(job, "done")
        config._record_generation(uid, config._video_history if video else config._photo_history)
        try:
            number = await db.log_gen(uid, "video" if video else "edit", key, cost)
            caption = gen_caption.build(_name(data), cost, number=number, **info)
            await common.check_expiring_credits(uid)
        except Exception as exc:
            await common.notify_admin_error(f"{context} {key}: учёт после доставки", exc)
        if preview is not None:
            await _preview(msg, preview, video, caption, kb)
        with suppress(Exception):
            await wait.delete()
    except asyncio.CancelledError:
        await refund("остановка")
        raise
    except Exception as exc:
        notice = await refund(f"exception:{type(exc).__name__}")
        await common.notify_admin_error(f"{context} {key} delivered={delivered}", exc,
                                        prompt=data.get("prompt", ""))
        if delivered:
            text = caption + "\nФайл уже у тебя, но превью показать не удалось."
        else:
            text = f"{config.client_error_text(exc)}\n{notice}".strip()
        await show_text(wait or msg, text, edit=bool(wait), reply_markup=_after(data) if key else _kb())
    finally:
        common.release_click(click)
        if active:
            await common.unmark_generation_active(uid)


@dp.callback_query(StateFilter(None, ToolState), F.data.startswith("tl:"))
async def expired_tool_button(cb: CallbackQuery):
    await cb.answer("Эта кнопка устарела. Открой раздел заново.")
