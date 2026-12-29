# -*- coding: utf-8 -*-
# Auto-split module "keyboards" — part of Neirosetkaa-bot (refactored from bot.py).
import asyncio, logging, os, re, uuid, base64, hashlib, hmac, json, time
import datetime
import datetime as _dt_tz
import time as _time_module
import asyncpg
import aiohttp
from aiohttp import web
import anthropic
from aiogram import Bot, Dispatcher, F
from aiogram.types import (
    Message, ChatMemberUpdated, InlineKeyboardMarkup,
    InlineKeyboardButton, CallbackQuery,
    LabeledPrice, PreCheckoutQuery, BufferedInputFile,
    ReplyKeyboardMarkup, KeyboardButton, WebAppInfo
)
from aiogram.filters import ChatMemberUpdatedFilter, JOIN_TRANSITION, StateFilter
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup

from config import (
    ALTERNATIVE_MODELS, ANIM_MODELS, CREDIT_PACKS, CUSTOM_EMOJI_IDS, DISABLED_MODELS, EDIT_MODELS, GEN_TOOLS,
    IMAGE_BRAND_MODELS, IMAGE_MODELS, MOTION_PRICES, PERSONAL_USERNAME, SHOP_CATEGORIES, UI_EMOJI_IDS,
    VIDEO_BRAND_MODELS, VIDEO_MODELS, WEBAPP_BASE_URL, gen_sections, is_admin, webapp_url,
)

def kb_error_with_alt(menu: str, model_key: str):
    """Клавиатура для сообщения об ошибке с альтернативой и кнопкой Назад."""
    rows = []
    alt_data = ALTERNATIVE_MODELS.get(menu, {}).get(model_key)
    # Отключённую альтернативу не предлагаем: раньше кнопка вела на модель,
    # которую сам же бот отвечал «сейчас недоступна».
    if alt_data and alt_data[1] in DISABLED_MODELS:
        alt_data = None
    if alt_data:
        alt_menu, alt_key, _alt_desc = alt_data
        # Получаем имя альтернативной модели
        if alt_menu == "img" and alt_key in IMAGE_MODELS:
            alt_name = IMAGE_MODELS[alt_key]["name"]
            alt_credits = IMAGE_MODELS[alt_key]["credits"]
            rows.append([InlineKeyboardButton(
                text=f"💡 Попробовать {alt_name} ({alt_credits} кр)",
                callback_data=f"alt_img:{alt_key}"
            )])
        elif alt_menu == "vid" and alt_key in VIDEO_MODELS:
            alt_name = VIDEO_MODELS[alt_key]["name"]
            alt_credits = VIDEO_MODELS[alt_key]["credits"]
            rows.append([InlineKeyboardButton(
                text=f"💡 Попробовать {alt_name} ({alt_credits} кр)",
                callback_data=f"alt_vid:{alt_key}"
            )])
    rows.append([InlineKeyboardButton(text="🔄 Попробовать ту же модель", callback_data=f"retry_{menu}:{model_key}")])
    rows.append([_eib("Главное меню", "back_main")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


# Кнопка розыгрыша в главном меню. Держим в памяти, а не читаем из базы:
# kb_main() синхронная и вызывается на каждый показ меню — ходить за этим в
# базу каждый раз незачем. Значение проставляется при старте бота и сразу же
# при сохранении настроек розыгрыша в панели.
_GW_BTN = {"url": "", "text": "🎁 Участвовать в розыгрыше"}


def set_giveaway_button(url: str = "", text: str = "") -> None:
    """Показать/убрать кнопку розыгрыша. Пустой url — кнопки нет."""
    _GW_BTN["url"] = (url or "").strip()
    if text:
        _GW_BTN["text"] = text.strip()[:60]


def giveaway_button_url() -> str:
    return _GW_BTN.get("url") or ""


# Кнопка «Обучение» в главном меню: как у розыгрыша — флаг в памяти, его
# ставит learning_menu при старте и при включении/выключении раздела в /admin.
_LEARN_BTN = {"on": False}


def set_learn_button(on: bool) -> None:
    _LEARN_BTN["on"] = bool(on)


# Кнопки GiftAPI в главном меню: видны, только когда услуга включена
# в админке GiftAPI (флаги обновляет gift_shop.sync_menu). Открывают магазин
# сразу на экране заказа (?svc=tgstars / ?svc=telegram / ?svc=steam).
_GIFT_BTNS = {"stars": False, "premium": False, "steam": False, "esim": False, "vps": False, "card": False}


def set_gift_buttons(stars: bool, premium: bool, steam: bool = False, esim: bool = False, vps: bool = False,
                     card: bool = False) -> None:
    _GIFT_BTNS["card"] = bool(card)
    _GIFT_BTNS["vps"] = bool(vps)
    _GIFT_BTNS["esim"] = bool(esim)
    _GIFT_BTNS["steam"] = bool(steam)
    _GIFT_BTNS["stars"], _GIFT_BTNS["premium"] = bool(stars), bool(premium)


from emoji_set import eid as _own_eid  # noqa: E402  свой набор значков, 23.12.2026


def _icon_btn(text: str, fallback: str, key: str, **kw) -> "InlineKeyboardButton":
    """Кнопка с премиум-иконкой из UI_EMOJI_IDS; без иконки — обычное эмодзи в тексте."""
    eid = UI_EMOJI_IDS.get(key, "")
    if eid:
        return InlineKeyboardButton(text=text, icon_custom_emoji_id=eid, **kw)
    return InlineKeyboardButton(text=f"{fallback} {text}", **kw)


def _gift_row():
    if not WEBAPP_BASE_URL:
        return []
    row = []
    if _GIFT_BTNS["stars"]:
        row.append(_icon_btn("Stars telegram", "⭐", "gift_stars", style="primary",
                                        web_app=WebAppInfo(url=webapp_url("/webapp/shop", svc="tgstars"))))
    if _GIFT_BTNS["premium"]:
        row.append(_icon_btn("Premium telegram", "💎", "gift_premium", style="primary",
                                        web_app=WebAppInfo(url=webapp_url("/webapp/shop", svc="telegram"))))
    rows = [row] if row else []
    if _GIFT_BTNS["steam"]:
        rows.append([_icon_btn("Пополнить Steam", "🎮", "gift_steam", style="primary",
                                          web_app=WebAppInfo(url=webapp_url("/webapp/shop", svc="steam")))])
    return rows


def _menu_btn(text: str, callback_data: str, fallback_emoji: str) -> "InlineKeyboardButton":
    """Кнопка меню: если для неё задана премиум-иконка в UI_EMOJI_IDS — иконка,
    иначе обычное эмодзи в тексте (чтобы не было двух значков сразу)."""
    if UI_EMOJI_IDS.get(callback_data):
        return _eib(text, callback_data)
    return InlineKeyboardButton(text=f"{fallback_emoji} {text}", callback_data=callback_data)


def esim_profile_row():
    if not _GIFT_BTNS["esim"] or not WEBAPP_BASE_URL:
        return []
    return [[_icon_btn("Мои eSIM", "📶", "gift_esim", web_app=WebAppInfo(
        url=webapp_url("/webapp/shop", svc="esim", tab="my")))]]


def welcome_services():
    names = [label for key, label in (("stars", "Stars"), ("premium", "Premium"), ("steam", "Steam"))
             if _GIFT_BTNS[key]]
    extra = "\n" + tg_emoji_ui("gift_stars", "⭐") + " <b>" + ", ".join(names) + "</b>" if names else ""
    if _GIFT_BTNS["esim"]:
        extra += "\n" + tg_emoji_ui("gift_esim", "📶") + " <b>eSIM</b> · интернет в поездках"
    return extra



def payment_card_button():
    return InlineKeyboardButton(text="Выпуск карты", icon_custom_emoji_id=_own_eid("p_card"),
                                callback_data="pc:home")


def kb_main(uid=None):
    # 04.12.2026: шесть разделов генерации убраны в папку «Генерации»
    # (menu_gen), добавлена «VPN-подборка» (menu_vpn, модуль vpn_menu.py).
    # 05.12.2026: «Обучение» (menu_learn, модуль learning_menu.py).
    return InlineKeyboardMarkup(inline_keyboard=[
        *([[InlineKeyboardButton(text=_GW_BTN["text"][:24], url=_GW_BTN["url"])]]
          if _GW_BTN.get("url") else []),
        *([[InlineKeyboardButton(text="Каталог", web_app=WebAppInfo(url=webapp_url("/webapp/shop")), style="success", icon_custom_emoji_id=UI_EMOJI_IDS.get("menu_catalog", "5197260068562676798"))]] if WEBAPP_BASE_URL else []),
        *_gift_row(),
        *([[payment_card_button()]] if _GIFT_BTNS["card"] else []),
        # eSIM: кнопка открывает Mini App; без Mini App — путь в чате через «Магазин» → «eSIM для поездок».
        *([[_icon_btn("Связь и путешествия", "📶", "gift_esim",
                                 web_app=WebAppInfo(url=webapp_url("/webapp/shop", svc="esim")))]]
          if _GIFT_BTNS["esim"] and WEBAPP_BASE_URL else
          [[_icon_btn("Связь и путешествия", "📶", "gift_esim", callback_data="es:menu")]]
          if _GIFT_BTNS["esim"] else []),
        *([[_icon_btn("Аренда серверов VPS", "🖥", "menu_vps",
                       web_app=WebAppInfo(url=webapp_url("/webapp/shop", svc="vps")))
            if WEBAPP_BASE_URL else _icon_btn("Аренда серверов VPS", "🖥", "menu_vps", callback_data="vp:home")]]
          if _GIFT_BTNS["vps"] else []),
        [_menu_btn("Генерации", "menu_gen", "🎨"), _eib("Магазин", "menu_shop")],
        *([[_menu_btn("Обучение", "menu_learn", "🎓"), _menu_btn("VPN-подборка", "menu_vpn", "🛡")],
           [_eib("Вопрос Александру", "menu_chat"), _eib("Мой профиль", "menu_profile")]]
          if _LEARN_BTN["on"] else
          [[_menu_btn("VPN-подборка", "menu_vpn", "🛡"), _eib("Вопрос Александру", "menu_chat")],
           [_eib("Мой профиль", "menu_profile")]]),
    ])


def _gen_tools_row(uid) -> list:
    """«Тренды» и «Инструменты»: клиенту — только включённые, админу — всегда."""
    def _on(trend: bool) -> bool:
        return is_admin(uid) or any(k.startswith("tool_trend") == trend and k not in DISABLED_MODELS
                                    for k in GEN_TOOLS)
    row = []
    if _on(True):
        row.append(InlineKeyboardButton(text="🔥 Тренды", callback_data="menu_trends"))
    if _on(False):
        row.append(InlineKeyboardButton(text="🧰 Инструменты", callback_data="menu_tools"))
    return row


def kb_generations(uid: int = 0):
    """Папка «Генерации»: те же разделы, что раньше были в главном меню,
    с теми же callback_data — дальше всё работает как прежде."""
    _tools = _gen_tools_row(uid)
    return InlineKeyboardMarkup(inline_keyboard=[
        *([_tools] if _tools else []),
        [_eib("Изображение",        "menu_image"), _eib("Видео",          "menu_video")],
        [_eib("Редактировать фото", "menu_edit"),  _eib("Анимировать фото", "menu_anim")],
        [_eib("Избранное",          "menu_favorites"), _eib("Купить кредиты", "menu_buy")],
        [_eib("Главное меню", "back_main")],
    ])


def kb_gen_back_row():
    """Нижний ряд для экранов внутри «Генераций»: назад в папку + главное меню."""
    return [InlineKeyboardButton(text="⬅️ Генерации", callback_data="menu_gen"),
            _eib("Главное меню", "back_main")]

def _active_brand_keys(models: dict, brands: dict, brand: str) -> list:
    return [k for k in brands.get(brand, []) if k in models and k not in DISABLED_MODELS]


def _brand_entry(kind: str, brand: str, label: str, eid_key: str, fallback_emoji: str,
                 always_folder: bool = False):
    """Кнопка бренда в меню «Изображение» / «Видео» (часть 38, 04.12.2026).

    У бренда несколько моделей → кнопка открывает папку с выбором модели
    («Kling 4.0 · от 129 кр ›»). Модель одна → кнопка ведёт сразу к ней,
    без лишнего экрана («FLUX 3 Max · 229 кр»). Нет включённых — кнопки нет.
    """
    import re as _re
    models = IMAGE_MODELS if kind == "image" else VIDEO_MODELS
    brands = IMAGE_BRAND_MODELS if kind == "image" else VIDEO_BRAND_MODELS
    keys = _active_brand_keys(models, brands, brand)
    if not keys:
        return None

    def _price(m):
        d = m.get("durations")
        return min(c for c, _ in d.values()) if d else int(m.get("credits", 0))

    if len(keys) == 1 and not always_folder:
        m = models[keys[0]]
        name = _re.sub(r'^[^\w\s]+\s*', '', m["name"]).strip()
        text = f"{name} · {_price(m)} кр"
        cb = f"{'imodel' if kind == 'image' else 'vmodel'}:{keys[0]}"
    else:
        text = f"{label} · от {min(_price(models[k]) for k in keys)} кр ›"
        cb = f"{'iband' if kind == 'image' else 'vband'}:{brand}"
    icon = UI_EMOJI_IDS.get(eid_key)
    if not icon:
        text = f"{fallback_emoji} {text}"
    if len(text) > 24:
        text = text.removesuffix(" ›").replace(" · ", " ").replace(" кр", "кр")
    if len(text) > 24:
        text = f"{label[:13]} от {min(_price(models[k]) for k in keys)} кр"
    return InlineKeyboardButton(text=text, callback_data=cb, icon_custom_emoji_id=icon or None)


def _brand_rows(kind: str, entries: list) -> list:
    buttons = [btn for e in entries if (btn := _brand_entry(kind, *e))]
    return [buttons[i:i+2] for i in range(0, len(buttons), 2)]


def kb_image_brands():
    """Верхний уровень: бренды. Несколько моделей — папка, одна — сразу модель."""
    return InlineKeyboardMarkup(inline_keyboard=[
        *_brand_rows("image", [
            ("gptimg",   "GPT Image",    "iband_gptimg",   "🤖"),
            ("nano",     "Nano Banana",  "iband_nano",     "🍌"),
            ("flux",     "Flux",         "iband_flux",     "🎭"),
            ("ideogram", "Ideogram",     "iband_ideogram", "✒️"),
            ("grok",     "Grok Imagine", "iband_grok",     "⚡"),
            ("muse",     "Muse Image",   "iband_muse",     "♾"),
            ("seedream", "Seedream",     "iband_seedream", "🌱"),
        ]),
        [_eib("Улучшить фото","menu_upscale")],
        kb_gen_back_row(),
    ])


# Маппинг бренда → ключи моделей (по возрастанию кредитов)
def model_button_text(name, credits):
    # Сохраняем версию и цену, в первую очередь убираем лишние слова.
    label = name.replace("Grok Imagine", "Grok")
    price = f" {credits} кр"
    if len(label + price) > 24:
        label = label.replace("Gemini Omni", "Omni").replace("GPT Image", "GPT")
    if len(label + price) > 24:
        label = label[:23-len(price)] + "…"
    return label + price



def kb_image_models_for_brand(brand: str):
    """Подменю конкретного бренда: список его моделей."""
    import re as _re
    brand_eid = UI_EMOJI_IDS.get(f"iband_{brand}", "")
    keys = IMAGE_BRAND_MODELS.get(brand, [])
    rows = []
    for key in keys:
        if key in IMAGE_MODELS and key not in DISABLED_MODELS:
            m = IMAGE_MODELS[key]
            clean_name = m['name'].strip()  # версию НЕ режем: «Nano Banana 2.1» ≠ «Nano Banana»
            if brand_eid:
                # есть кастомная иконка → убираем старое эмодзи из названия (без дублей)
                clean_name = _re.sub(r'^[^\w\s]+\s*', '', clean_name).strip()
            btn_kwargs = {"icon_custom_emoji_id": brand_eid} if brand_eid else {}
            rows.append([InlineKeyboardButton(
                text=model_button_text(clean_name, m['credits']),
                callback_data=f"imodel:{key}",
                **btn_kwargs
            )])
    rows.append([InlineKeyboardButton(text="⬅️ Назад", callback_data="back_img_brands")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


# Старое имя для обратной совместимости (используется в /again и т.п.)
def kb_image_models():
    return kb_image_brands()

def kb_video_brands():
    """Верхний уровень: бренды. Несколько моделей — папка, одна — сразу модель.
    Kling всегда папка: в ней ещё Motion Control."""
    return InlineKeyboardMarkup(inline_keyboard=[
        *_brand_rows("video", [
            ("kling",    "Kling",       "vband_kling",    "🎞", True),
            ("veo",      "Gemini Omni", "vband_veo",      "🎥"),
            ("seedance", "Seedance",    "vband_seedance", "🎬"),
            ("minimax",  "MiniMax H3",  "vband_minimax",  "🌀"),
            ("flux",     "FLUX 3 Max",  "vband_flux",     "🚀"),
            ("wan",      "Wan",         "vband_wan",      "🌊"),
            ("grok",     "Grok",        "vband_grok",     "⚡"),
            ("muse",     "Muse Video",  "vband_muse",     "♾"),
            ("magi",     "MAGI",        "vband_magi",     "🎥"),
            ("mischief", "Mischief",    "vband_mischief", "😈"),
        ]),
        kb_gen_back_row(),
    ])


# Маппинг бренда → ключи моделей видео (по возрастанию кредитов)
def kb_video_models_for_brand(brand: str):
    """Подменю конкретного видео-бренда: список его моделей."""
    import re as _re
    brand_eid = UI_EMOJI_IDS.get(f"vband_{brand}", "")
    keys = VIDEO_BRAND_MODELS.get(brand, [])
    rows = []
    for key in keys:
        if key in VIDEO_MODELS and key not in DISABLED_MODELS:
            m = VIDEO_MODELS[key]
            clean_name = m['name'].strip()  # версию НЕ режем: «Nano Banana 2.1» ≠ «Nano Banana»
            if brand_eid:
                # есть кастомная иконка → убираем старое эмодзи из названия (без дублей)
                clean_name = _re.sub(r'^[^\w\s]+\s*', '', clean_name).strip()
            btn_kwargs = {"icon_custom_emoji_id": brand_eid} if brand_eid else {}
            rows.append([InlineKeyboardButton(
                text=model_button_text(clean_name, m['credits']),
                callback_data=f"vmodel:{key}",
                **btn_kwargs
            )])
    # Motion Control живёт в подменю Kling. Раньше он был ОПИСАН в тексте этого
    # экрана, но кнопки не было ни здесь, ни в главном меню — раздел был полностью
    # недоступен клиентам, хотя код работал.
    if brand == "kling":
        try:
            _min_motion = min(MOTION_PRICES.values())
        except Exception:
            _min_motion = 0
        _mc_kwargs = {"icon_custom_emoji_id": brand_eid} if brand_eid else {}
        rows.append([InlineKeyboardButton(
            text=(f"Motion Control от {_min_motion}кр" if _min_motion else "Motion Control"),
            callback_data="menu_motion",
            **_mc_kwargs
        )])
    rows.append([InlineKeyboardButton(text="⬅️ Назад", callback_data="back_vid_brands")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


# Старое имя для обратной совместимости
def kb_video_models():
    return kb_video_brands()

def kb_confirm(prefix: str, key: str):
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="🚀 Генерировать", callback_data=f"go:{prefix}:{key}"),
            InlineKeyboardButton(text="✍️ Изменить промт", callback_data=f"chprompt:{prefix}:{key}"),
        ],
        [_eib("Главное меню", "back_main")],
    ])

def kb_buy():
    rows = []
    for key, p in CREDIT_PACKS.items():
        eid = UI_EMOJI_IDS.get(f"pack_{key}", "")
        btn = InlineKeyboardButton(
            text=f"{p['credits']} кр · {p['price']} ₽",
            callback_data=f"buy:{key}",
            **{"icon_custom_emoji_id": eid} if eid else {}
        )
        if not rows or len(rows[-1]) == 2:
            rows.append([])
        rows[-1].append(btn)
    rows.append([_eib("Я оплатил, но не пришло", "payment_issue")])
    rows.append(kb_gen_back_row())
    return InlineKeyboardMarkup(inline_keyboard=rows)

def kb_pay_method(pack_key: str):
    p = CREDIT_PACKS[pack_key]
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(
            text=f"СБП - {p['price']}₽",
            callback_data=f"payfk:{pack_key}:sbp",
            **pay_btn_kwargs()
        )],
        [InlineKeyboardButton(text="‹ Назад к пакетам", callback_data="menu_buy")],
    ])

def kb_after(menu: str, model_key: str = ""):
    rows = [
        [
            InlineKeyboardButton(text="🔄 Ещё раз",       callback_data=f"again:{menu}:{model_key}"),
            InlineKeyboardButton(text="🎯 Сменить модель", callback_data=f"menu_{menu}"),
        ],
        [
            InlineKeyboardButton(text="❤️ В избранное",    callback_data="fav_save"),
            _eib("Купить кредиты", "menu_buy"),
        ],
        [_eib("Главное меню", "new_main")],
    ]
    return InlineKeyboardMarkup(inline_keyboard=rows)

def kb_cancel():
    return InlineKeyboardMarkup(inline_keyboard=[
        [_eib("Главное меню", "back_main")]
    ])


def kb_chat_presets():
    """Быстрые пресеты при входе в консультанта - типичные вопросы одним кликом."""
    return InlineKeyboardMarkup(inline_keyboard=[
        [_eib("Помоги с промтом для фото",      "chat_preset:prompt_img", "chat_prompt_img")],
        [_eib("Помоги с промтом для видео",     "chat_preset:prompt_vid", "chat_prompt_vid")],
        [_eib("Настройка VPN",                  "chat_preset:vpn",        "chat_vpn")],
        [_eib("Как зарегистрироваться в нейросети", "chat_preset:register", "chat_register")],
        [_eib("Сравнить нейросети",             "chat_preset:compare",    "chat_compare")],
        [_eib("Другой вопрос",                  "chat_free_question",     "chat_other")],
        [_eib("Главное меню",                   "back_main")],
    ])


def kb_chat_ongoing():
    """Клавиатура во время активного диалога - чтобы можно было вернуться к пресетам."""
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📋 Быстрые пресеты", callback_data="chat_presets_again")],
        [_eib("Главное меню", "back_main")],
    ])


def kb_after_consultant_reply(intent: str | None = None, model_hint: str | None = None):
    """Умная клавиатура под ответом консультанта.

    Всегда ведёт на МЕНЮ ВЫБОРА МОДЕЛИ, не на конкретную - клиент должен
    сам выбрать что использовать. model_hint игнорируется (оставлен в сигнатуре
    для обратной совместимости).

    intent: 'image' | 'video' | 'edit' | 'animate' | None
    """
    rows = []
    if intent == "image":
        rows.append([InlineKeyboardButton(
            text="🎨 Создать фото",
            callback_data="menu_image"
        )])
    elif intent == "video":
        rows.append([InlineKeyboardButton(
            text="🎬 Создать видео",
            callback_data="menu_video"
        )])
    elif intent == "edit":
        rows.append([InlineKeyboardButton(
            text="✏️ Изменить фото",
            callback_data="menu_edit"
        )])
    elif intent == "animate":
        rows.append([InlineKeyboardButton(
            text="🏃 Анимировать фото",
            callback_data="menu_anim"
        )])
    rows.append([InlineKeyboardButton(text="⬅️ Назад", callback_data="menu_chat"),
                 _eib("Главное меню", "back_main")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def kb_aspect_image(model_key: str):
    """Выбор формата для изображений."""
    ratios = [
        ("1:1 Квадрат",    "1:1"),
        ("16:9 Широкий",   "16:9"),
        ("9:16 Сторис",    "9:16"),
        ("4:3 Фото",       "4:3"),
        ("3:4 Портрет",    "3:4"),
    ]
    rows = []
    for i in range(0, len(ratios), 2):
        row = []
        for label, ratio in ratios[i:i+2]:
            row.append(InlineKeyboardButton(
                text=label,
                callback_data=f"iaspect:{model_key}:{ratio}"
            ))
        rows.append(row)
    rows.append([_eib("Главное меню", "back_main")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def kb_aspect_video(model_key: str):
    """Выбор формата для видео (только те, что модель реально умеет).

    Gemini Omni/Veo делают только 16:9 и 9:16 — раньше кнопка 1:1 была у всех,
    и такой заказ либо падал с ошибкой, либо молча превращался в 16:9.
    """
    _allowed = (VIDEO_MODELS.get(model_key) or {}).get("aspects") or ["16:9", "9:16", "1:1"]
    ratios = [r for r in (
        ("16:9 Горизонталь", "16:9"),
        ("9:16 Вертикаль",   "9:16"),
        ("1:1 Квадрат",      "1:1"),
    ) if r[1] in _allowed]
    rows = [[InlineKeyboardButton(text=label, callback_data=f"vaspect:{model_key}:{ratio}") for label, ratio in ratios]]
    rows.append([_eib("Главное меню", "back_main")])
    return InlineKeyboardMarkup(inline_keyboard=rows)

def kb_back():
    return InlineKeyboardMarkup(inline_keyboard=[
        [_eib("Главное меню", "back_main")]
    ])

def kb_contact():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="💌 Написать Александру", url=f"https://t.me/{PERSONAL_USERNAME}")]
    ])


def kb_reply(is_admin: bool = False) -> ReplyKeyboardMarkup:
    """Постоянная нижняя панель кнопок."""
    rows = [
        # Обычная кнопка, НЕ web_app: мини-приложение, открытое с нижней
        # клавиатуры, Telegram запускает без данных входа — оплата падала
        # с «откройте заново /start» по кругу (23.11.2026). Бот отвечает на
        # неё инлайн-кнопкой, с которой данные передаются.
        [KeyboardButton(text="🛒 Каталог")]
            if WEBAPP_BASE_URL else [KeyboardButton(text="🛍️ Магазин")],
        [KeyboardButton(text="📷 Создать фото"), KeyboardButton(text="🎬 Создать видео")],
        [KeyboardButton(text="👤 Мой профиль"), KeyboardButton(text="🏡 Главное меню")],
    ]
    if is_admin:
        # Сообщество — пока тест, кнопка видна только админу
        if WEBAPP_BASE_URL:
            # обычная кнопка: бот ответит инлайн-кнопкой — только так Telegram передаёт данные входа
            rows.append([KeyboardButton(text="🧠 Сообщество")])
        rows.append([KeyboardButton(text="🛠️ Админ панель")])
    return ReplyKeyboardMarkup(keyboard=rows, resize_keyboard=True, persistent=True)

# ══════════════════════════════════════════════════════════
#  FSM СОСТОЯНИЯ
# ══════════════════════════════════════════════════════════

def _eib(text: str, callback_data: str, eid_key: str = "") -> "InlineKeyboardButton":
    """Создаёт InlineKeyboardButton с icon_custom_emoji_id из UI_EMOJI_IDS."""
    eid = UI_EMOJI_IDS.get(eid_key or callback_data, "")
    if eid:
        return InlineKeyboardButton(text=text, callback_data=callback_data, icon_custom_emoji_id=eid)
    return InlineKeyboardButton(text=text, callback_data=callback_data)


def _is_emoji_char(ch: str) -> bool:
    """True если первый символ — настоящий эмодзи. tg-emoji требует внутри РОВНО один
    эмодзи, иначе Telegram отклоняет всё сообщение (баг с '𝕏' у Grok)."""
    if not ch:
        return False
    o = ord(ch[0])
    return (
        0x1F300 <= o <= 0x1FAFF or 0x2600 <= o <= 0x27BF or 0x2190 <= o <= 0x21FF
        or 0x1F000 <= o <= 0x1F0FF or 0x1F1E6 <= o <= 0x1F1FF
        or o in (0x2B50, 0x2B55, 0x2705, 0x274C, 0x2764, 0x203C, 0x2049, 0x2122, 0x2139)
    )


def tg_emoji_ui(key: str, fallback: str = "") -> str:
    """Возвращает <tg-emoji> тег для UI-элемента по ключу из UI_EMOJI_IDS."""
    eid = UI_EMOJI_IDS.get(key, "")
    if eid and _is_emoji_char(fallback):
        return f'<tg-emoji emoji-id="{eid}">{fallback}</tg-emoji>'
    return fallback


def tg_emoji(svc: dict, fallback: str = "") -> str:
    """Возвращает <tg-emoji> тег если есть emoji_id и валидный фолбэк-эмодзи, иначе текст."""
    fb  = fallback or svc.get("emoji", "")
    key = svc.get("_key", "")
    eid = svc.get("emoji_id") or CUSTOM_EMOJI_IDS.get(key, "")
    if eid and _is_emoji_char(fb):
        return f'<tg-emoji emoji-id="{eid}">{fb}</tg-emoji>'
    return fb


def _btn_emoji_id(key: str, s: dict) -> str:
    """Возвращает emoji_id для icon_custom_emoji_id в InlineKeyboardButton, или ''."""
    return s.get("emoji_id") or CUSTOM_EMOJI_IDS.get(key, "") or CUSTOM_EMOJI_IDS.get(s.get("_key", ""), "")


def pay_btn_kwargs() -> dict:
    """Кастомное эмодзи для кнопок оплаты — то же, что на кнопке «Купить кредиты»."""
    eid = UI_EMOJI_IDS.get("menu_buy", "")
    return {"icon_custom_emoji_id": eid} if eid else {}


def _shop_back_cat(key: str) -> str:
    for _, title, keys_list in SHOP_CATEGORIES:
        if key in keys_list:
            return title.replace(" ", "_").lower()
    return "чат_и_текст"


def kb_vid_duration(model_key: str):
    """Клавиатура выбора длительности для Kling-моделей."""
    m = VIDEO_MODELS.get(model_key, {})
    durations = m.get("durations", {})
    rows = []
    # Сортируем по возрастанию длительности
    for sec in sorted(durations.keys()):
        credits, price = durations[sec]
        rows.append([InlineKeyboardButton(
            text=f"🎬 {sec} секунд - {credits} кр",
            callback_data=f"vdur:{model_key}:{sec}"
        )])
    rows.append([InlineKeyboardButton(text="⬅️ Назад", callback_data="menu_video")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def kb_admin_panel():
    _gpt = {"icon_custom_emoji_id": CUSTOM_EMOJI_IDS["chatgpt"]} if CUSTOM_EMOJI_IDS.get("chatgpt") else {}
    _cl  = {"icon_custom_emoji_id": CUSTOM_EMOJI_IDS["claude"]} if CUSTOM_EMOJI_IDS.get("claude") else {}
    _ap  = {"icon_custom_emoji_id": CUSTOM_EMOJI_IDS["appstore"]} if CUSTOM_EMOJI_IDS.get("appstore") else {}
    _px  = {"icon_custom_emoji_id": CUSTOM_EMOJI_IDS["perplexity"]} if CUSTOM_EMOJI_IDS.get("perplexity") else {}
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Статистика",          callback_data="adm_stat_menu",      icon_custom_emoji_id=_own_eid("p_chart", "5190481218600189255")),
         InlineKeyboardButton(text="Аналитика",           callback_data="adm_analytics_menu", icon_custom_emoji_id=_own_eid("p_search", "5296265790654264117"))],
        [InlineKeyboardButton(text="💰 Прибыль / себестоимость", callback_data="adm_profit")],
        [InlineKeyboardButton(text="Найти по ID",         callback_data="adm_find",           icon_custom_emoji_id=_own_eid("p_id", "5389071547065457874")),
         InlineKeyboardButton(text="💳 Балансы",          callback_data="adm_balance_menu")],
        [InlineKeyboardButton(text="🧾 История платежей",  callback_data="adm_payments"),
         InlineKeyboardButton(text="Блокировки",          callback_data="adm_blocks",         icon_custom_emoji_id=_own_eid("p_ban", "5361709792186351461"))],
        [InlineKeyboardButton(text="🎟 Промокоды",         callback_data="adm_promos"),
         InlineKeyboardButton(text="🤖 Модели",           callback_data="adm_models")],
        [InlineKeyboardButton(text="🛍 Продажи магазина",  callback_data="adm_shop_sales"),
         InlineKeyboardButton(text="💵 Редактор цен",      callback_data="adm_prices")],
        [InlineKeyboardButton(text="⏳ Неоплаченные заказы", callback_data="adm_unpaid")],
        [InlineKeyboardButton(text="🔄 Закончилась подписка", callback_data="adm_expired")],
        [InlineKeyboardButton(text="🤝 Премиум-рефералка", callback_data="adm_refprem")],
        [InlineKeyboardButton(text="🏢 Партнёры (наценка)", callback_data="adm_partners")],
        [InlineKeyboardButton(text="🔗 Оплата по ссылке", callback_data="adm_linkpay")],
        [InlineKeyboardButton(text="🎓 Обучение", callback_data="adm_learn"),
         InlineKeyboardButton(text="🛡 VPN-подборка", callback_data="adm_vpn")],
        [InlineKeyboardButton(text="🎨 Премиум-эмодзи", callback_data="adm_pemoji")],
        [InlineKeyboardButton(text="🔐 Вход в аккаунт", callback_data="adm_creds")],
        [InlineKeyboardButton(text="Приветствие",         callback_data="adm_welcome",        icon_custom_emoji_id=_own_eid("h_wave", "5190859184312167965")),
         InlineKeyboardButton(text="Рассылка",            callback_data="adm_broadcast",      icon_custom_emoji_id=_own_eid("p_mega", "5907027384439148391"))],
        [InlineKeyboardButton(text="Техобслуживание",     callback_data="adm_maintenance",    icon_custom_emoji_id=_own_eid("p_gear", "5458865216597012027"))],
        [InlineKeyboardButton(text="Консультации — только в личке", callback_data="adm_assistant")],
        [InlineKeyboardButton(text="ChatGPT Mini App",    callback_data="adm_gpt_webapp", **_gpt)],
        [InlineKeyboardButton(text="Claude Mini App",     callback_data="adm_claude_webapp", **_cl)],
        [InlineKeyboardButton(text="Perplexity Mini App", callback_data="adm_perplexity_webapp", **_px)],
        # Пока раздел выключен, вход в него только отсюда. После включения он появится в меню и каталоге.
        [payment_card_button(),
         *([InlineKeyboardButton(text="Карта в Mini App", icon_custom_emoji_id=_own_eid("p_card"),
                                 web_app=WebAppInfo(url=webapp_url("/webapp/shop", svc="payment_card")))]
           if WEBAPP_BASE_URL else [])],
        [InlineKeyboardButton(text="⭐ GiftAPI", callback_data="adm_gft:menu")],
        [InlineKeyboardButton(text="Настройка App Store", callback_data="adm_nsgifts", **_ap)],
        *([[InlineKeyboardButton(text="🧠 Сообщество (тест)", web_app=WebAppInfo(url=webapp_url("/webapp/community")))]] if WEBAPP_BASE_URL else []),
        *([[InlineKeyboardButton(text="🎛️ Mini App (бета)", web_app=WebAppInfo(url=webapp_url("/webapp/admin")))]] if WEBAPP_BASE_URL else []),
        [_eib("Главное меню", "back_main")],
    ])

def kb_block_actions(target_id: int, currently_blocked: bool):
    action = "adm_unblock" if currently_blocked else "adm_block"
    label = "✅ Разблокировать" if currently_blocked else "🚫 Заблокировать"
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=label, callback_data=f"{action}:{target_id}")],
        [InlineKeyboardButton(text="⬅️ Назад", callback_data="adm_blocks")],
    ])


def kb_stat_menu():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📅 Сегодня",      callback_data="adm_stat_day"),
         InlineKeyboardButton(text="📆 7 дней",        callback_data="adm_stat_week")],
        [InlineKeyboardButton(text="🗓 30 дней",       callback_data="adm_stat_month"),
         InlineKeyboardButton(text="🔎 Выбрать день",  callback_data="adm_stat_pick")],
        [InlineKeyboardButton(text="◀️ Панель",        callback_data="adm_back")],
    ])

def kb_balance_menu():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="💰 Начислить кредиты", callback_data="adm_give_credits"),
         InlineKeyboardButton(text="📉 Расход по юзеру",   callback_data="adm_spend")],
        [InlineKeyboardButton(text="🔍 Аудит всех юзеров", callback_data="adm_bal_audit_all")],
        [InlineKeyboardButton(text="👤 Аудит юзера по ID",  callback_data="adm_bal_audit_one")],
        [InlineKeyboardButton(text="✏️ Установить баланс", callback_data="adm_bal_set")],
        [InlineKeyboardButton(text="➖ Снять кредиты",     callback_data="adm_bal_deduct")],
        [InlineKeyboardButton(text="🔧 Исправить все автоматом", callback_data="adm_bal_fix_all")],
        [InlineKeyboardButton(text="⬅️ Назад в админку",    callback_data="adm_back")],
    ])


def _all_models_map():
    return {s: d for s, _, d in gen_sections()}

def _section_label(s: str) -> str:
    return {"image": "📷 Фото", "video": "🎬 Видео", "edit": "🖌 Редактирование", "anim": "🏃 Анимация",
            "tool": "🧰 Функции", "service": "🎭 Motion Control и улучшение"}.get(s, s)
