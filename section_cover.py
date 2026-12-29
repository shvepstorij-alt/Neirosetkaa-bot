"""HTML-экраны Telegram. Входящие сообщения заменять нельзя, только отвечать."""
import logging
from pathlib import Path
from urllib.parse import unquote_plus

from aiogram.types import FSInputFile, InputMediaPhoto

ASSETS = Path(__file__).resolve().parent / "webapp_assets"
_file_ids: dict[str, str] = {}
RECEIPT_TEXT = "Приветствую! Оплатил заказ"  # начало текста из common._ask_for_receipt
RETRY_ADVICE = "Попробуй ещё раз. Если не помогает — отправь /start, это перезапустит бота."


def _is_result(message):
    # У готовой генерации есть своя клавиатура. Превью должно остаться в чате.
    rows = getattr(getattr(message, "reply_markup", None), "inline_keyboard", None)
    # Просьба прислать чек тоже остаётся: в ней номер заказа и кнопка с готовым текстом.
    return isinstance(rows, (list, tuple)) and any(
        getattr(b, "callback_data", None) == "fav_save"
        or (getattr(b, "callback_data", None) or "").startswith("tl:again:")
        or RECEIPT_TEXT in unquote_plus(getattr(b, "url", None) or "")
        for row in rows for b in row
    )


async def _delete(message):
    try:
        await message.delete()
    except Exception:
        logging.debug("Не удалось убрать прежний экран", exc_info=True)


async def show_text(message, text, *, edit=True, parse_mode="HTML", **kwargs):
    """Подменю без обложки. Возвращает сообщение для следующего обновления."""
    edit = edit and not _is_result(message)
    if edit and not getattr(message, "photo", None):
        try:
            return await message.edit_text(text, parse_mode=parse_mode, **kwargs)
        except Exception as exc:
            if "message is not modified" in str(exc).lower():
                return message
            logging.debug("Не удалось изменить текст", exc_info=True)
    sent = await message.answer(text, parse_mode=parse_mode, **kwargs)
    if edit and getattr(message, "photo", None):
        await _delete(message)
    return sent


async def show_section(message, section, text, reply_markup, *, edit=False):
    """edit=True только при переходе из инлайн-меню, не при /start."""
    edit = edit and not _is_result(message)
    path = ASSETS / f"cover_{section}.png"
    if not text.strip() or len(text) > 1024 or not path.is_file():
        return await show_text(message, text, edit=edit, reply_markup=reply_markup,
                               disable_web_page_preview=True)

    photo = _file_ids.get(section) or FSInputFile(path)
    try:
        if edit and getattr(message, "photo", None):
            media = InputMediaPhoto(media=photo, caption=text, parse_mode="HTML")
            sent = await message.edit_media(media=media, reply_markup=reply_markup)
        else:
            if edit:
                await _delete(message)
            sent = await message.answer_photo(photo=photo, caption=text, parse_mode="HTML",
                                              reply_markup=reply_markup)
    except Exception as exc:
        if "message is not modified" in str(exc).lower():
            return message
        _file_ids.pop(section, None)
        logging.warning("Обложка %s недоступна, отправляем текст", section, exc_info=True)
        return await show_text(message, text, edit=edit and bool(getattr(message, "photo", None)),
                               reply_markup=reply_markup, disable_web_page_preview=True)

    if getattr(sent, "photo", None):
        _file_ids[section] = sent.photo[-1].file_id
    return sent
