# -*- coding: utf-8 -*-
"""Premium-эмодзи middleware.

Автоматически заменяет известные обычные эмодзи на премиум (custom) эмодзи
во ВСЕХ исходящих сообщениях — без правок в сотнях мест:

* в HTML-тексте и подписях  → оборачивает эмодзи в <tg-emoji emoji-id="...">…</tg-emoji>
  (только при parse_mode="HTML", иначе тег показался бы как текст);
* на инлайн-кнопках          → если текст кнопки начинается с такого эмодзи,
  переносит его в icon_custom_emoji_id и убирает из текста.

Уже существующие <tg-emoji> теги (из tg_emoji_ui / model_title_n) не трогаются.
Чтобы добавить новый эмодзи — просто допиши пару «эмодзи: id» в PREMIUM_EMOJI.
"""
import re
import logging

from aiogram.client.session.middlewares.base import BaseRequestMiddleware
from config import UI_EMOJI_IDS
import emoji_set

# ── Обычный эмодзи (БЕЗ variation selector) → id премиум-эмодзи ───────────────
PREMIUM_EMOJI = {
    "❌": "5271934564699226262",
    "✅": "5429501538806548545",
    "⚠": "5447644880824181073",
    "💵": "5300787605237931515",
    "📦": "5298900838989701082",
    "👇": "5470177992950946662",
    "👎": "5294010026585777874",
    "🎁": "5449800250032143374",
    "👋": "5440431182602842059",
    "✨": "5251676977785483690",
    "🎉": "5461151367559141950",
    "💸": "5316709465616031741",
    "➕": "5397916757333654639",
    "🔑": "5330115548900501467",
    "🎟": "5431742115870700579",
    "🔧": "5348239232852836489",
    "⬅": "5816895683256390576",
    "◀": "5816895683256390576",
    "1️⃣": "5426872181302771169",
    "1⃣": "5426872181302771169",
    "2️⃣": "5427054987995791430",
    "2⃣": "5427054987995791430",
    "3️⃣": "5427160442327808993",
    "3⃣": "5427160442327808993",
    "4️⃣": "5429229156275598979",
    "4⃣": "5429229156275598979",
    # Значки рассылок (23.12.2026)
    "⌨": "5472111548572900003",
    "☕": "5395463497783983254",
    "⚡": "5456140674028019486",
    "✈": "5361600266225326825",
    "✉": "5253742260054409879",
    "❗": "5274099962655816924",
    "⭐": "5438496463044752972",
    "🇫🇷": "5202132623060640759",
    "🌍": "5399898266265475100",
    "🌐": "5447410659077661506",
    "🌷": "5404835520150773707",
    "🎄": "5463156670609768068",
    "🎙": "5294339927318739359",
    "🎨": "5431456208487716895",
    "🎮": "5467583879948803288",
    "🐟": "5382210409824525356",
    "💎": "5427168083074628963",
    "💾": "5389107968388118121",
    "📄": "5388571741721213408",
    "📅": "5388986661331808995",
    "📈": "5244837092042750681",
    "📞": "5467539229468793355",
    "📣": "5424818078833715060",
    "📶": "5391222629896040985",
    "🔁": "5375473130850502090",
    "🔗": "5271604874419647061",
    "🖥": "5389017202844252816",
    "🚀": "5445284980978621387",
    "🤖": "5372981976804366741",
    "🤝": "5357080225463149588",
    "🥂": "5372923951796198347",
    "🥐": "5388976044172655295",
    "🧩": "5389021613775668324",
    "🪙": "5379600444098093058",
}

# ── Вариант A: переиспользуем уже имеющиеся кастомные иконки ──────────────────
_VARIANT_A = {
    "📷": "menu_image", "📸": "menu_image",
    "🎬": "menu_video", "🎥": "menu_video",
    "👤": "menu_profile",
    "🛍": "menu_shop",
    "💳": "menu_buy", "💰": "menu_buy",
    "🏠": "back_main", "🏡": "back_main",
    "❤": "menu_favorites",
    "🔍": "menu_upscale",
    "🏃": "menu_anim",
    "🖌": "menu_edit",
    "💬": "menu_chat",
}
for _ch, _key in _VARIANT_A.items():
    _eid = UI_EMOJI_IDS.get(_key, "")
    if _eid:
        PREMIUM_EMOJI.setdefault(_ch, _eid)

# 23.12.2026: свой набор значков поверх старых id (откат — EMOJI_SET=old)
PREMIUM_EMOJI.update(emoji_set.char_map())

_VS16 = "️"
_BUILTIN = dict(PREMIUM_EMOJI)   # зашитые в код — их не перетираем наборами


def _rebuild() -> None:
    global _keys, _emoji_re
    _keys = sorted(PREMIUM_EMOJI.keys(), key=len, reverse=True)
    _emoji_re = re.compile("(" + "|".join(re.escape(k) for k in _keys) + ")" + _VS16 + "?")


_rebuild()


def norm(ch: str) -> str:
    """Ключ словаря: эмодзи без variation selector."""
    return (ch or "").replace(_VS16, "").strip()


def register(mapping: dict, override: bool = False) -> int:
    """Добавить пары «эмодзи → id премиум-эмодзи» на лету (05.12.2026, админка
    «🎨 Премиум-эмодзи»). override=False не трогает уже известные эмодзи.
    Возвращает, сколько добавлено/заменено."""
    n = 0
    for ch, eid in (mapping or {}).items():
        k = norm(ch)
        if not k or not str(eid).isdigit():
            continue
        if k in PREMIUM_EMOJI and not override:
            continue
        if PREMIUM_EMOJI.get(k) != str(eid):
            PREMIUM_EMOJI[k] = str(eid)
            n += 1
    if n:
        _rebuild()
    return n


def unregister(chars) -> None:
    """Вернуть эмодзи к исходному виду (зашитые в код — к своим id)."""
    for ch in chars:
        k = norm(ch)
        if k in _BUILTIN:
            PREMIUM_EMOJI[k] = _BUILTIN[k]
        else:
            PREMIUM_EMOJI.pop(k, None)
    _rebuild()
_protect_re = re.compile(r"<tg-emoji\b[^>]*>.*?</tg-emoji>", re.S)


# Telegram принимает не больше 100 entities на сообщение: лишние отбрасывает, и в длинных
# списках пропали бы жирный текст и ссылки. Сверх лимита оставляем обычные эмодзи.
_MAX_ENTITIES = 95
_tag_re = re.compile(r"<(?:b|i|u|s|a|code|pre|strong|em|blockquote|tg-emoji|tg-spoiler)\b", re.I)


def _convert(text: str, budget: list) -> str:
    def _repl(m):
        ch = m.group(1)
        if budget[0] <= 0:
            return m.group(0)
        budget[0] -= 1
        return f'<tg-emoji emoji-id="{PREMIUM_EMOJI[ch]}">{m.group(0)}</tg-emoji>'
    return _emoji_re.sub(_repl, text)


def premiumize_text(text: str) -> str:
    """Заменяет эмодзи на <tg-emoji>, НЕ трогая уже существующие <tg-emoji> теги."""
    if not text:
        return text
    budget = [_MAX_ENTITIES - len(_tag_re.findall(text))]
    if "<tg-emoji" not in text:
        return _convert(text, budget)
    out = []
    last = 0
    for m in _protect_re.finditer(text):
        out.append(_convert(text[last:m.start()], budget))
        out.append(m.group(0))
        last = m.end()
    out.append(_convert(text[last:], budget))
    return "".join(out)


def _premiumize_buttons(markup) -> None:
    rows = getattr(markup, "inline_keyboard", None)  # только инлайн-кнопки
    if not rows:
        return
    for row in rows:
        for btn in row:
            if getattr(btn, "icon_custom_emoji_id", None):
                continue  # иконка уже задана (например через _eib)
            t = getattr(btn, "text", "") or ""
            m = _emoji_re.match(t)
            if not m:
                continue
            eid = PREMIUM_EMOJI.get(m.group(1))
            if not eid:
                continue
            rest = t[m.end():].lstrip()
            if not rest:
                continue  # не оставляем кнопку без текста
            try:
                btn.text = rest
                object.__setattr__(btn, "icon_custom_emoji_id", eid)
            except Exception:
                pass


class PremiumEmojiMiddleware(BaseRequestMiddleware):
    async def __call__(self, make_request, bot, method):
        # В исключении Telegram может оказаться весь CopyTextButton с кодом.
        if getattr(method, "protect_content", None) is True and any(
                getattr(b, "copy_text", None) for row in
                (getattr(getattr(method, "reply_markup", None), "inline_keyboard", None) or []) for b in row):
            return await make_request(bot, method)
        orig_text = getattr(method, "text", None)
        orig_caption = getattr(method, "caption", None)
        buttons = []
        try:
            pm = getattr(method, "parse_mode", None)
            if isinstance(pm, str) and pm.lower() == "html":
                if orig_text:
                    method.text = premiumize_text(orig_text)
                if orig_caption:
                    method.caption = premiumize_text(orig_caption)
            markup = getattr(method, "reply_markup", None)
            if markup is not None:
                for row in getattr(markup, "inline_keyboard", None) or []:
                    for btn in row:
                        buttons.append((btn, getattr(btn, "text", ""), getattr(btn, "icon_custom_emoji_id", None)))
                _premiumize_buttons(markup)
        except Exception as e:
            logging.warning(f"premium emoji middleware: {e}")
        try:
            return await make_request(bot, method)
        except Exception as e:
            # 28.11.2026: Telegram отклонил премиум-эмодзи (DOCUMENT_INVALID и т.п.) — клиент не получил
            # код App Store. Повторяем то же сообщение с обычными эмодзи.
            msg = str(e)
            if not any(k in msg for k in ("DOCUMENT_INVALID", "EMOJI", "emoji", "ENTITY", "STICKER")):
                raise
            logging.warning(f"premium emoji rejected, resending plain: {msg[:120]}")
            if orig_text is not None:
                method.text = orig_text
            if orig_caption is not None:
                method.caption = orig_caption
            for btn, text, icon in buttons:
                try:
                    btn.text = text
                    object.__setattr__(btn, "icon_custom_emoji_id", icon)
                except Exception:
                    pass
            return await make_request(bot, method)
