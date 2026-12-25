import gift_shop
from gpt_order_card import send as service_card_send
from payment_receipt import safe_send as send_payment_receipt
# -*- coding: utf-8 -*-
# Auto-split module "handlers_shop" — part of Neirosetkaa-bot (refactored from bot.py).
import asyncio, logging, os, re, uuid, base64, hashlib, hmac, json, time
import datetime
import datetime as _dt_tz

# Нехватка монеток обнаруживается ВНУТРИ транзакции, а ответить клиенту нужно
# СНАРУЖИ: cb.answer() — это HTTP-запрос в Telegram, и раньше он выполнялся с
# открытой транзакцией, удерживая коннекцию пула всё время запроса. Исключение
# выходит из транзакции (откатывая её) и отвечает уже без коннекции.
# Самопроверка после повторного аудита, 29.09.2026.
class _NoCoins(Exception):
    pass


def _plan_hash(name) -> str:
    """Короткий отпечаток НАЗВАНИЯ тарифа для payload Telegram Stars.

    В payload раньше лежал только номер позиции в каталоге: shop:сервис:2.
    Счёт живёт долго — клиент может оплатить его через неделю. Если за это
    время тариф удалили или переставили, оплата читала «того, кто теперь
    стоит вторым», и клиент получал не то, за что заплатил. А если каталог
    стал короче — обработчик падал на IndexError ДО захвата платежа: деньги
    получены, записи нет нигде, тревоги нет.

    Отпечаток фиксированной длины решает обе беды: тариф ищется по имени,
    а не по месту, и в 128 байт payload влезает любое название.
    Повторный внешний аудит 30.09.2026, пункт №9.
    """
    import hashlib as _hl
    return _hl.sha1(str(name or "").strip().encode("utf-8")).hexdigest()[:8]


async def _stars_manual_alert(uid: int, payload: str, amount: int, why: str):
    """Платёж Stars получен, но товар определить нельзя — зовём владельца.

    Сами ничего не подбираем и не выдаём. Платёж уже записан в
    stars_payments без отметки выдачи, поэтому о нём ещё и напомнит
    почасовая сводка «Stars: оплачено, выдачи не было»."""
    try:
        await bot.send_message(
            ADMIN_ID,
            f"🚨 <b>Stars: оплачено, товар не определён</b>\n\n"
            f"👤 {await _who_user(uid)}\n"
            f"⭐ {amount} Stars\n"
            f"payload: <code>{payload}</code>\n"
            f"Причина: {why}\n\n"
            f"Тариф из счёта в каталоге не найден — подбирать замену по "
            f"номеру позиции нельзя, клиент оплатил другое. Выдай вручную.",
            parse_mode="HTML")
    except Exception as _e_sma:
        logging.error(f"stars manual alert uid={uid}: {_e_sma}")
import time as _time_module
import asyncpg
import aiohttp
from aiohttp import web
import anthropic
from section_cover import show_section, show_text, RETRY_ADVICE
from aiogram import Bot, Dispatcher, F
from aiogram.types import (
    Message, ChatMemberUpdated, InlineKeyboardMarkup,
    InlineKeyboardButton, CallbackQuery,
    LabeledPrice, PreCheckoutQuery, BufferedInputFile,
    ReplyKeyboardMarkup, KeyboardButton
)
from aiogram.filters import ChatMemberUpdatedFilter, JOIN_TRANSITION, StateFilter
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup

from config import (
    ADMIN_ID, CREDIT_PACKS, IMAGE_MODELS, PERSONAL_USERNAME, SHOP_CATALOG, SHOP_CATEGORIES,
    VIDEO_MODELS, REF_WELCOME_CREDITS, COINS_REF_PERCENT, COINS_REF_REPEAT_PERCENT, _rand_sfx, _ref_bonus_for_count, bot, dp, fk_pay_url, pending_fk_payments,
    tg_name,
)
from states import (
    PromoState, ShopPromoState,
)
from db import (
    add_credits_batch, check_promo_for_user, deduct_coins, fk_get_order, fk_save_order, get_coins,
    mark_promo_used, mark_stars_delivered,
    get_credits, get_pool, get_user, log_payment, redeem_promo, get_order_num, get_setting,
)
from emoji_set import eid as _own_eid
from keyboards import (
    _btn_emoji_id, _eib, _icon_btn, kb_buy, pay_btn_kwargs, tg_emoji, tg_emoji_ui,
)
from common import (
    _who_user, _pack_shop, _mark_order_fulfilled,
    shop_price_for, partner_tag, shop_price_pair,
    check_not_blocked, fk_check_order_status, fk_create_order, fk_credit_paid_order, fk_monitor_order, process_referral_bonus,
    fk_card_line, admin_order_card_track, fk_amount_short,
)

# Старые дубликаты сервисов из БД, которые надо скрыть из магазина (по названию).
# Автоматический App Store теперь живёт под ключом 'appstore' (NS Gifts).
_HIDDEN_SHOP_NAMES = {"iCloud/AppStore", "iCloud / AppStore", "iCloud/App Store", "iCloud / App Store"}

@dp.callback_query(F.data.startswith("shop_renew:"))
async def shop_renew(cb: CallbackQuery):
    # Кнопка «Продлить» из напоминания об истечении. Напоминание могло прийти
    # несколько дней назад — редактировать старое сообщение (>48ч) Telegram НЕ даёт,
    # поэтому шлём ВСЕГДА СВЕЖИМ сообщением витрину тарифов сервиса. Так кнопка
    # не «замолкает» независимо от возраста напоминания.
    try:
        await cb.answer()          # сразу гасим «часики» на кнопке
    except Exception:
        pass
    key = cb.data.split(":")[1] if ":" in cb.data else ""
    s = SHOP_CATALOG.get(key)
    if not s and key:
        _kl = key.lower()
        for _k, _v in SHOP_CATALOG.items():
            if isinstance(_v, dict) and (_k.lower() == _kl or _kl in _v.get("name", "").lower()):
                key, s = _k, _v
                break
    if key == "telegram" and await gift_shop.enabled("premium"):
        from handlers_giftapi import start_screen
        text, kb = start_screen("premium", cb.from_user.username)
        await cb.message.answer(text, reply_markup=kb)
        return
    _shop_kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🛍 Магазин", callback_data="menu_shop")]])
    try:
        if s and s.get("plans"):
            _order = sorted(range(len(s["plans"])), key=lambda i: s["plans"][i].get("price", 0))
            _rprices = {}
            for _i2 in range(len(s["plans"])):
                _rprices[_i2] = await shop_price_for(
                    cb.from_user.id, key, s["plans"][_i2].get("price", 0))
            plans_text = ""
            for _n, i in enumerate(_order, 1):
                p = s["plans"][i]
                plans_text += (f"  {_n}. <b>{p.get('name','')} - {_rprices[i]}₽/мес</b>\n"
                               f"     <i>{p.get('desc','')}</i>\n")
            text = (
                f"{tg_emoji(s)} <b>{s['name']}</b>\n\n"
                f"<i>{s['desc']}</i>\n\n"
                f"Доступные тарифы:\n{plans_text}\n"
                f"<b>👇 Выбери тариф для продления:</b>"
            )
            rows = []
            for i in _order:
                p = s["plans"][i]
                rows.append([InlineKeyboardButton(
                    text=f"{p.get('name','')} - {_rprices[i]}₽/мес",
                    callback_data=f"shop_confirm:{key}:{i}")])
            rows.append([InlineKeyboardButton(text="⬅️ В магазин", callback_data="menu_shop")])
            await bot.send_message(cb.from_user.id, text, parse_mode="HTML",
                                   reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
        else:
            await bot.send_message(
                cb.from_user.id,
                "🛍 Открой магазин и выбери сервис для продления 👇",
                reply_markup=_shop_kb)
    except Exception as _e:
        logging.error(f"shop_renew failed key={key!r}: {_e}")
        try:
            await bot.send_message(
                cb.from_user.id,
                "🛍 Открой магазин для продления подписки 👇",
                reply_markup=_shop_kb)
        except Exception:
            pass


async def _build_shop_menu(uid=None):
    """Строит (text, kb) магазина. Используется и inline-кнопкой, и нижней reply-кнопкой."""
    text = (
        "<b>Магазин подписок</b>\n\n"
        "<i>Оплата по СБП в рублях. Активация за 5–30 минут после оплаты.</i>"
    )
    # Порядок кнопок задаётся SHOP_ORDER (по ключу ИЛИ имени, регистронезависимо).
    # Всё, что не попало в SHOP_ORDER — в конец (в порядке словаря), чтобы ничего не пропало.
    try:
        from config import SHOP_ORDER as _SHOP_ORDER
    except Exception:
        _SHOP_ORDER = []

    def _shop_rank(_k, _s):
        _kl = (_k or "").lower()
        _nl = ((_s or {}).get("name", "") or "").lower()
        for _i, _tok in enumerate(_SHOP_ORDER):
            if _tok == _kl or (_tok and _tok in _nl):
                return _i
        return 10_000

    ordered_keys = [
        _k for _k, _ in sorted(SHOP_CATALOG.items(),
                               key=lambda _kv: _shop_rank(_kv[0], _kv[1]))
    ]

    rows = []
    row = []
    for key in ordered_keys:
        s = SHOP_CATALOG.get(key)
        if not s:
            continue
        # Скрываем старый ручной дубликат App Store (заменён на appstore через NS Gifts)
        if key != "appstore" and (s.get("name") or "").strip() in _HIDDEN_SHOP_NAMES:
            continue
        # NS Gifts сервисы — кастомный callback, показываем даже без plans
        if s.get("_nsgifts"):
            _eid = _btn_emoji_id(key, s)
            row.append(InlineKeyboardButton(
                text=(s['name'] if _eid else f"{s['emoji']} {s['name']}")[:24],
                callback_data="nsg_start",
                **{"icon_custom_emoji_id": _eid} if _eid else {}
            ))
            if len(row) == 2:
                rows.append(row)
                row = []
            continue
        if not s.get("plans"):
            continue
        _eid = _btn_emoji_id(key, s)
        row.append(InlineKeyboardButton(
            text=(s['name'] if _eid else f"{s['emoji']} {s['name']}")[:24],
            callback_data=f"shop_svc:{key}",
            **{"icon_custom_emoji_id": _eid} if _eid else {}
        ))
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    if await gift_shop.enabled("payment_card"):
        from keyboards import payment_card_button
        rows.insert(0, [payment_card_button()])
    if await gift_shop.enabled("vps"):
        rows.insert(0, [InlineKeyboardButton(text="🖥 Аренда серверов VPS", callback_data="vp:home")])
    if await gift_shop.enabled("esim"):
        rows.insert(0, [_icon_btn("eSIM для поездок", "🌍", "gift_esim", callback_data="es:start")])
    if await gift_shop.enabled("steam"):
        rows.insert(0, [_icon_btn("Пополнить Steam", "🎮", "gift_steam", callback_data="gft:start:steam")])
    if await gift_shop.enabled("stars"):
        rows.insert(0, [_icon_btn("Telegram Stars", "⭐", "gift_stars", callback_data="gft:start:stars")])
    # Каталог NS Gifts: гифт-карты игр и сервисов (Battle.net, EA, Nintendo, PS, Roblox…)
    rows.append([InlineKeyboardButton(
        text="🎁 Гифт-карты и игры",
        callback_data="nsg_shop"
    )])
    rows.append([InlineKeyboardButton(
        text="💬 Другой сервис",
        callback_data="shop_other"
    )])
    rows.append([_eib("Главное меню", "back_main")])
    kb = InlineKeyboardMarkup(inline_keyboard=rows)
    return text, kb


@dp.callback_query(F.data == "menu_shop")
async def menu_shop(cb: CallbackQuery):
    text, kb = await _build_shop_menu(cb.from_user.id)
    await show_section(cb.message, "shop", text, kb, edit=True)
    await cb.answer()


@dp.message(F.text.contains("Магазин"), StateFilter("*"))
async def reply_shop(message: Message, state: FSMContext):
    """Нижняя reply-кнопка «🛍️ Магазин» — открывает каталог новым сообщением."""
    await state.clear()
    text, kb = await _build_shop_menu(message.from_user.id)
    await show_section(message, "shop", text, kb)


@dp.callback_query(F.data == "shop_other")
async def shop_other(cb: CallbackQuery):
    text = (
        "💬 <b>Другой сервис</b>\n\n"
        "Не нашёл нужный сервис в каталоге?\n"
        "Напиши Александру - оформим любую подписку:\n\n"
        "• Любой AI-сервис\n"
        "• Любой тариф\n"
        "• Оплата в рублях\n\n"
        "👇 Нажми кнопку и напиши что нужно:"
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(
            text="✍️ Написать Александру",
            url=f"https://t.me/{PERSONAL_USERNAME}"
        )],
        [InlineKeyboardButton(text="⬅️ В магазин", callback_data="menu_shop")],
    ])
    await show_text(cb.message, text, reply_markup=kb)
    await cb.answer()


@dp.callback_query(F.data.startswith("shop_cat:"))
async def shop_category(cb: CallbackQuery):
    # Редирект в общий магазин - категории больше не используются
    await menu_shop(cb)


@dp.callback_query(F.data == "menu_subs")
async def menu_subs(cb: CallbackQuery):
    uid = cb.from_user.id
    pool = await get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT service_key, service_name, plan_name, expires_at FROM user_subscriptions "
            "WHERE user_id=$1 AND is_active=TRUE AND expires_at>NOW() ORDER BY expires_at", uid)
    if not rows:
        await show_text(cb.message,
            "📋 <b>Мои подписки</b>\n\nУ тебя пока нет активных подписок. Выбери подписку в магазине.",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [_eib("Магазин", "menu_shop")],
                [_eib("Главное меню", "back_main")],
            ]))
        await cb.answer()
        return
    import datetime as _dt_s
    lines = ["📋 <b>Мои подписки</b>\n"]
    kb_rows = []
    for r in rows:
        try:
            # user_subscriptions.expires_at — TIMESTAMP БЕЗ зоны (naive). Раньше
            # из него вычиталось aware-now → TypeError → «ещё 0 дн.» у всех
            # (скрин 20.11.2026: «0 дн. (до 25.11.2026)»). Считаем по датам,
            # приводя обе стороны к одному виду.
            _exp = r["expires_at"]
            _now = (_dt_s.datetime.now(_exp.tzinfo) if _exp.tzinfo
                    else _dt_s.datetime.now())
            days = max(0, (_exp.date() - _now.date()).days)
        except Exception:
            days = 0
        nm = r["service_name"]; pl = r["plan_name"] or ""
        lines.append(f"\n• <b>{tg_name(nm)}{(' ' + tg_name(pl)) if pl else ''}</b>\n  ещё {days} дн. (до {r['expires_at'].strftime('%d.%m.%Y')})")
        scat = SHOP_CATALOG.get(r["service_key"], {}) or {}
        plans = scat.get("plans", [])
        idx = next((i for i, p in enumerate(plans) if (p.get("name") or "") == pl), 0)
        if r["service_key"] in SHOP_CATALOG:
            kb_rows.append([InlineKeyboardButton(text=f"🔄 Продлить {nm}"[:24], callback_data=f"sub_renew:{r['service_key']}:{idx}")])
    kb_rows.append([_eib("Главное меню", "back_main")])
    await show_text(cb.message, "\n".join(lines), reply_markup=InlineKeyboardMarkup(inline_keyboard=kb_rows))
    await cb.answer()


@dp.callback_query(F.data.startswith("sub_renew:"))
async def sub_renew(cb: CallbackQuery, state: FSMContext):
    parts = cb.data.split(":")
    key = parts[1] if len(parts) > 1 else ""
    idx = parts[2] if len(parts) > 2 else "0"
    try:
        cb = cb.model_copy(update={"data": f"shop_confirm:{key}:{idx}"})  # CallbackQuery в aiogram 3 заморожен — cb.data = … падало
        await shop_confirm(cb, state)
    except Exception as _e:
        logging.error(f"sub_renew failed key={key!r} idx={idx!r}: {_e}")
        try:
            await cb.answer()
        except Exception:
            pass
        # Фолбэк: открываем витрину сервиса свежим сообщением
        try:
            cb = cb.model_copy(update={"data": f"shop_renew:{key}"})  # CallbackQuery в aiogram 3 заморожен — cb.data = … падало
            await shop_renew(cb)
        except Exception:
            pass


async def build_service_screen(key: str, uid: int = 0, username=None):
    """Строит экран сервиса магазина (текст + клавиатура).
    Возвращает (text, kb) либо (None, None), если сервис/тарифы не найдены.
    Используется и в callback shop_svc, и в deep-link /start shop_<key>.

    uid нужен для партнёрских цен: клиент партнёра видит каталог с наценкой,
    и показ обязан совпадать с тем, что спишется при оплате."""
    if key in ("telegram", "tgstars", "steam"):
        product = {"telegram": "premium", "tgstars": "stars", "steam": "steam"}[key]
        if await gift_shop.enabled(product):
            if product == "steam":
                from handlers_giftapi import steam_menu
                return await steam_menu()
            from handlers_giftapi import start_screen
            return start_screen(product, username)
    s = SHOP_CATALOG.get(key)
    if not s or not s.get("plans"):
        return None, None
    _order = sorted(range(len(s["plans"])), key=lambda i: s["plans"][i].get("price", 0))
    # Пара цен: полная (её зачёркиваем) и к оплате. У обычного клиента они равны.
    _prices, _full = {}, {}
    _promo_left = 0
    _promo_pct = 0
    for i in range(len(s["plans"])):
        if uid:
            _f, _c, _pc, _left = await shop_price_pair(uid, key, s["plans"][i].get("price", 0))
            _full[i], _prices[i] = _f, _c
            _promo_left = max(_promo_left, _left)
            _promo_pct = max(_promo_pct, _pc)
        else:
            _b = int(s["plans"][i].get("price", 0) or 0)
            _full[i] = _prices[i] = _b
    plans_text = ""
    for _n, i in enumerate(_order, 1):
        p = s["plans"][i]
        # Показываем ОДНУ итоговую сумму и рядом процент скидки — без «было → стало».
        _dsc = (f" <i>(−{_promo_pct}%)</i>"
                if (_promo_pct > 0 and _full[i] > _prices[i]) else "")
        _pr = f"<b>{_prices[i]}₽/мес</b>{_dsc}"
        _pd = (p.get('desc') or '').strip()
        plans_text += (f"  {_n}. <b>{tg_name(p.get('name',''))}</b> - {_pr}\n"
                       + (f"     <blockquote>{tg_name(_pd)}</blockquote>\n" if _pd else ""))
    # Лимит Telegram — 4096 символов. У «Другого сервиса» 90+ тарифов,
    # у Cursor длинные описания → «message is too long» (20.11.2026).
    # Если не влезает — список без описаний, а если и так много — только
    # кнопки (цены и так на них написаны).
    _many = len(s["plans"]) > 12
    if len(plans_text) + len(s.get('desc') or '') > 3300:
        plans_text = "".join(
            f"  {_n}. <b>{tg_name(s['plans'][i].get('name',''))}</b> - <b>{_prices[i]}₽</b>\n"
            for _n, i in enumerate(_order, 1))
    if len(plans_text) + len(s.get('desc') or '') > 3300 or _many:
        plans_text = "<i>Цены — на кнопках ниже.</i>\n"
    _promo_line = ""
    if _promo_pct > 0 and any(_full[i] > _prices[i] for i in _prices):
        _promo_line = (f"🏷 <b>Скидка {_promo_pct}%</b> уже учтена в ценах"
                       + (f" — действует ещё {_promo_left} дн." if _promo_left else "")
                       + "\n\n")
    _sd = (s.get('desc') or '').strip()
    if len(_sd) > 1500:
        _sd = _sd[:1500].rsplit(' ', 1)[0] + '…'
    text = (
        f"{tg_emoji(s)} <b>{tg_name(s['name'])}</b>\n\n"
        + (f"<blockquote>{tg_name(_sd)}</blockquote>\n\n" if _sd else "") +
        f"{_promo_line}"
        f"Доступные тарифы:\n{plans_text}\n"
        f"<b>👇 Выбери тариф:</b>"
    )
    buttons = []
    for n, i in enumerate(_order, 1):
        name = s["plans"][i].get("name") or f"Тариф {n}"
        price = f" · {_prices[i]}₽"
        if len(name + price) > 24:
            # Номер совпадает с полным названием над клавиатурой. Цену не обрезаем.
            prefix = f"{n}. "
            name = prefix + name[:23 - len(prefix + price)].rstrip() + "…"
        buttons.append(InlineKeyboardButton(text=name + price, callback_data=f"shop_confirm:{key}:{i}"))
    rows = [buttons[i:i+2] for i in range(0, len(buttons), 2)]
    # Только для ChatGPT: кнопка «Установить Приложение» с премиум-эмодзи.
    if key == "chatgpt":
        try:
            _inst_btn = InlineKeyboardButton(
                text="Установить Приложение", callback_data="gpt_install_app",
                icon_custom_emoji_id=_own_eid("m_ChatGPT", "5796185041717433060"))
        except Exception:
            _inst_btn = InlineKeyboardButton(
                text="📲 Установить Приложение", callback_data="gpt_install_app")
        rows.append([_inst_btn])
    rows.append([InlineKeyboardButton(text="⬅️ Назад", callback_data="menu_shop")])
    return text, InlineKeyboardMarkup(inline_keyboard=rows)


# ── Виртуальные номера (22.11.2026) ─────────────────────────────────────
# Номер покупается только через мини-приложение: там выбирается сервис и
# страна, а бот сам покупает номер. Обычная оплата тарифа в чате уходила в
# ручную выдачу, и клиент оставался без номера.
def is_sms_service(key: str, name: str = "") -> bool:
    s = f"{key or ''} {name or ''}".lower()
    import re as _re
    return bool(_re.search(r"(^|[^a-z])sms([^a-z]|$)", s)) or "смс" in s or ("номер" in s and "виртуал" in s)


async def _sms_redirect(cb: CallbackQuery, key: str) -> None:
    from aiogram.types import WebAppInfo
    from config import webapp_url
    s = SHOP_CATALOG.get(key) or {}
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📱 Выбрать номер", style="success",
                              web_app=WebAppInfo(url=webapp_url("/webapp/shop", svc=key)))],
        [InlineKeyboardButton(text="⬅️ Назад", callback_data="menu_shop")],
    ])
    text = (f"{tg_emoji(s)} <b>{s.get('name', 'Виртуальные номера')}</b>\n\n"
            "Номер для приёма SMS-кода при регистрации в любом сервисе.\n\n"
            "Нажмите «Выбрать номер»: выберите сервис и страну, оплатите — номер "
            "и код придут сюда в чат автоматически. Если код не придёт, номер "
            "можно бесплатно заменить или вернуть деньги монетками.")
    await show_text(cb.message, text, reply_markup=kb)
    await cb.answer()


@dp.callback_query(F.data.startswith("shop_svc:"))
async def shop_service(cb: CallbackQuery):
    key = cb.data.split(":")[1]
    s = SHOP_CATALOG.get(key)
    if not s:
        await cb.answer("Сервис не найден", show_alert=True)
        return
    if key == "telegram" and await gift_shop.enabled("premium"):
        from handlers_giftapi import start_screen
        text, kb = start_screen("premium", cb.from_user.username)
        await cb.answer()
        await cb.message.answer(text, reply_markup=kb)
        return
    if is_sms_service(key, s.get("name", "")):
        await _sms_redirect(cb, key)
        return
    if not s.get("plans"):
        logging.warning(f"shop_service: no plans for key={key!r}")
        await cb.answer("У этого сервиса пока нет тарифов. Напишите Александру.", show_alert=True)
        return
    text, kb = await build_service_screen(key, cb.from_user.id, cb.from_user.username)
    await show_text(cb.message, text, reply_markup=kb)
    await cb.answer()


@dp.callback_query(F.data == "gpt_install_app")
async def gpt_install_app(cb: CallbackQuery):
    """Device selection; the old callback remains valid on existing messages."""
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🤖 Android", callback_data="gpt_install_app:android"),
         InlineKeyboardButton(text="🍎 iPhone", callback_data="gpt_install_app:iphone"),
         InlineKeyboardButton(text="💻 Компьютер", callback_data="gpt_install_app:desktop")],
        [InlineKeyboardButton(text="⬅️ Назад", callback_data="shop_svc:chatgpt")]
    ])
    await _show_gpt_install_screen(cb,"📲 <b>Установить приложение ChatGPT</b>\n\nВыберите ваше устройство:",kb)


async def _show_gpt_install_screen(cb,txt,kb):
    try:await cb.answer()
    except Exception:logging.warning('Install guide callback acknowledgement unavailable')
    try:
        await cb.message.edit_text(txt, reply_markup=kb, parse_mode="HTML",
                                   disable_web_page_preview=True)
    except Exception as exc:
        if 'message is not modified' in str(exc).casefold():return
        try:
            await cb.message.answer(txt, reply_markup=kb, parse_mode="HTML",
                                    disable_web_page_preview=True)
        except Exception:
            # Malformed admin HTML must not make installation help unusable.
            import html as _html
            plain=_html.unescape(re.sub(r'<[^>]*>','',txt))
            await cb.message.answer(plain, reply_markup=kb, parse_mode=None,
                                    disable_web_page_preview=True)


@dp.callback_query(F.data.startswith("gpt_install_app:"))
async def gpt_install_platform(cb: CallbackQuery):
    platform=str(cb.data).split(':',1)[-1]
    if platform not in ('android','iphone','desktop'):
        await cb.answer('Устройство не найдено. Откройте выбор устройства заново.',show_alert=True)
        return
    from install_guides import load_guides
    kb=InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="⬅️ Назад к устройствам", callback_data="gpt_install_app")]
    ])
    try:
        guides=await load_guides(get_setting)
        txt=guides[platform]
    except Exception as exc:
        logging.warning('Install guide unavailable: stage=settings_read; platform=%s; type=%s',platform,type(exc).__name__)
        txt='Инструкция сейчас не загрузилась из-за технической ошибки. Вернитесь к выбору устройства и попробуйте ещё раз или напишите в поддержку.'
    await _show_gpt_install_screen(cb,txt,kb)


@dp.callback_query(F.data.startswith("shop_confirm:"))
async def shop_confirm(cb: CallbackQuery, state: FSMContext):
    """Экран подтверждения заказа - до оплаты."""
    if await state.get_state() == ShopPromoState.waiting_code.state:
        await state.set_state(None)
    parts = cb.data.split(":")
    key = parts[1]
    plan_idx = int(parts[2])
    if key == "telegram" and await gift_shop.enabled("premium"):
        return await shop_service(cb)
    s = SHOP_CATALOG.get(key)
    if not s or plan_idx >= len(s["plans"]):
        await cb.answer("Тариф недоступен. " + RETRY_ADVICE, show_alert=True)
        return
    if is_sms_service(key, s.get("name", "")):
        await _sms_redirect(cb, key)
        return
    p = s["plans"][plan_idx]
    uid = cb.from_user.id
    # Цена ДЛЯ ЭТОГО клиента: у клиента партнёра — с наценкой.
    # Копируем тариф, чтобы не портить общий каталог в памяти.
    p = dict(p); p["price"] = await shop_price_for(uid, key, p.get("price", 0))

    # Проверяем применённый промокод из состояния
    data = await state.get_data()
    promo_code = data.get(f"shop_promo_{key}_{plan_idx}")
    promo_discount = 0
    promo_text = ""
    base_price = p["price"]

    if promo_code:
        ok_p, _, promo = await check_promo_for_user(promo_code, uid)
        # Промокод действует только на свой сервис (service_key), если он задан.
        _psvc = (promo or {}).get("service_key")
        if ok_p and promo and promo["kind"] == "percent" and (not _psvc or _psvc == key):
            promo_discount = promo["value"]
            promo_text = f"\n🎟 Промокод <code>{tg_name(promo_code)}</code>: -{promo_discount}%"

    final_price = max(1, int(base_price * (100 - promo_discount) / 100)) if promo_discount > 0 else base_price
    price_line = f"<s>{base_price}₽</s> → <b>{final_price}₽</b>/мес{promo_text}" if promo_discount > 0 else f"<b>{base_price}₽/мес</b>"

    text = (
        f"📋 <b>Подтверждение заказа</b>\n\n"
        f"{tg_emoji(s)} <b>{tg_name(s['name'])} {tg_name(p['name'])}</b>\n"
        f"💵 Стоимость: {price_line}\n\n"
        + (f"<blockquote><b>Что входит</b>\n{tg_name(p['desc'])}</blockquote>\n\n" if (p.get('desc') or '').strip() else "") +
        f"Выбери способ оплаты:"
    )

    rows = [
        [InlineKeyboardButton(
            text=f"Оплатить — {final_price}₽",
            callback_data=f"shop_pay_sbp:{key}:{plan_idx}:{final_price}",
            icon_custom_emoji_id=_own_eid("p_card", "5357079680002310747")
        )],
    ]
    if not promo_code:
        rows.append([InlineKeyboardButton(
            text="🎟 Применить промокод",
            callback_data=f"shop_promo_apply:{key}:{plan_idx}"
        )])
    else:
        rows.append([InlineKeyboardButton(
            text="Убрать промокод",
            callback_data=f"shop_promo_remove:{key}:{plan_idx}"
        )])
    rows.append([InlineKeyboardButton(text="⬅️ Назад", callback_data=f"shop_svc:{key}")])

    kb = InlineKeyboardMarkup(inline_keyboard=rows)
    try:
        await cb.message.edit_text(text, reply_markup=kb, parse_mode="HTML")
    except Exception:
        await cb.message.answer(text, reply_markup=kb, parse_mode="HTML")
    await cb.answer()


@dp.callback_query(F.data.startswith("shop_promo_apply:"))
async def shop_promo_apply(cb: CallbackQuery, state: FSMContext):
    parts = cb.data.split(":")
    key, plan_idx = parts[1], parts[2]
    await state.set_state(ShopPromoState.waiting_code)
    await state.update_data(shop_promo_key=key, shop_promo_plan=plan_idx)
    await show_text(cb.message,
        "🎟 <b>Введи промокод</b>\n\nОтправь код одним сообщением:",
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="Отмена", callback_data=f"shop_confirm:{key}:{plan_idx}")]
        ])
    )
    await cb.answer()


@dp.message(ShopPromoState.waiting_code)
async def shop_promo_receive(message: Message, state: FSMContext):
    code = (message.text or "").strip().upper()
    data = await state.get_data()
    key = data.get("shop_promo_key", "")
    plan_idx = data.get("shop_promo_plan", "0")
    uid = message.from_user.id

    ok, msg_txt, promo = await check_promo_for_user(code, uid)
    if not ok:
        await message.answer(
            f"❌ {tg_name(msg_txt)}", parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="⬅️ Назад", callback_data=f"shop_confirm:{key}:{plan_idx}")]
            ])
        )
        await state.set_state(None)
        return

    if promo["kind"] != "percent":
        await message.answer(
            "⚠️ Этот промокод даёт кредиты, а не скидку на подписку.\n"
            "Для оплаты подписок работают только промокоды со скидкой (%).",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="⬅️ Назад", callback_data=f"shop_confirm:{key}:{plan_idx}")]
            ])
        )
        await state.set_state(None)
        return

    _psvc = promo.get("service_key")
    if _psvc and _psvc != key:
        _svcname = (SHOP_CATALOG.get(_psvc, {}) or {}).get("name", _psvc)
        await message.answer(
            f"⚠️ Этот промокод действует только на <b>{tg_name(_svcname)}</b> и не применяется к этому сервису.",
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="⬅️ Назад", callback_data=f"shop_confirm:{key}:{plan_idx}")]
            ])
        )
        await state.set_state(None)
        return

    await state.update_data(**{f"shop_promo_{key}_{plan_idx}": code})
    await state.set_state(None)
    await message.answer(
        f"✅ Промокод <code>{tg_name(code)}</code> применён — скидка {promo['value']}%!",
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="✅ Перейти к оплате", callback_data=f"shop_confirm:{key}:{plan_idx}")]
        ])
    )


@dp.callback_query(F.data.startswith("shop_promo_remove:"))
async def shop_promo_remove(cb: CallbackQuery, state: FSMContext):
    parts = cb.data.split(":")
    key, plan_idx = parts[1], parts[2]
    data = await state.get_data()
    promo_key = f"shop_promo_{key}_{plan_idx}"
    if promo_key in data:
        await state.update_data(**{promo_key: None})
    await cb.answer("Промокод убран")
    # Перерисовываем экран
    fake_cb = type("FakeCB", (), {
        "data": f"shop_confirm:{key}:{plan_idx}",
        "from_user": cb.from_user,
        "message": cb.message,
        "answer": cb.answer,
    })()
    await shop_confirm(fake_cb, state)


@dp.callback_query(F.data.startswith("shop_pay_sbp:"))
async def shop_pay_sbp(cb: CallbackQuery, state: FSMContext):
    """Оплата СБП через FreeKassa."""
    parts = cb.data.split(":")
    key = parts[1]
    plan_idx = int(parts[2])
    if key == "telegram" and await gift_shop.enabled("premium"):
        return await shop_service(cb)
    s = SHOP_CATALOG.get(key)
    if not s or plan_idx >= len(s.get("plans", [])):
        await cb.answer("Тариф недоступен. " + RETRY_ADVICE, show_alert=True)
        return
    if is_sms_service(key, s.get("name", "")):
        await _sms_redirect(cb, key)
        return
    p = s["plans"][plan_idx]
    uid = cb.from_user.id
    # Цена ДЛЯ ЭТОГО клиента: у клиента партнёра — с наценкой.
    # Копируем тариф, чтобы не портить общий каталог в памяти.
    p = dict(p); p["price"] = await shop_price_for(uid, key, p.get("price", 0))
    # SECURITY: цену НЕ берём из callback_data. Промокод — из state, с повторной валидацией.
    _data = await state.get_data()
    _promo_code = _data.get(f"shop_promo_{key}_{plan_idx}")
    promo_final = None
    if _promo_code:
        _ok_p, _, _promo = await check_promo_for_user(_promo_code, uid)
        if _ok_p and _promo and _promo.get("kind") == "percent":
            promo_final = max(1, int(p["price"] * (100 - _promo["value"]) / 100))
    import time as _time
    order_id = f"shop_{uid}_{int(_time.time())}{_rand_sfx()}"

    # Считаем итоговую сумму ДО записи в БД — чтобы сохранить правильную сумму
    user_coins = await get_coins(uid)
    # Применяем промокодную цену если передана
    price_after_promo = promo_final if promo_final and promo_final < p["price"] else p["price"]
    # Цена БЕЗ монеток — именно она уходит в платёжную ссылку СБП/карты на этом
    # экране, и именно её должен ждать вебхук. Монетки списываются отдельными
    # кнопками (shop_coins_sbp / shop_full_coins), и они сами обновляют amount_rub.
    # Раньше в БД писалась сумма «со скидкой на монетки», которые ещё не списаны, —
    # заказ и реальный платёж расходились.
    price_for_link = price_after_promo
    coins_used = 0
    if user_coins >= 1:
        coins_used = int(min(user_coins, price_after_promo))
        price_after_promo = max(0, price_after_promo - coins_used)
    final_shop_price = price_after_promo

    # Сохраняем заказ в БД с суммой, соответствующей платёжной ссылке
    pool = await get_pool()
    async with pool.acquire() as conn:
        await conn.execute("""
            INSERT INTO fk_orders (order_id, user_id, credits, amount_rub, pack, promo_code)
            VALUES ($1, $2, $3, $4, $5, $6)
            ON CONFLICT (order_id) DO NOTHING
        """, order_id, uid, 0, price_for_link if price_for_link > 0 else p["price"],
            _pack_shop(key, plan_idx, p.get("name","")),
            (_promo_code.strip().upper() if (promo_final and promo_final < p["price"] and _promo_code) else None))
        try:
            _onum = await conn.fetchval("SELECT num FROM fk_orders WHERE order_id=$1", order_id)
        except Exception:
            _onum = None
    _onum_str = f"#{_onum}" if _onum else order_id

    # Номер для сверки в FreeKassa: до оплаты у платежа ещё нет внутреннего номера
    # FreeKassa (intid) — он присваивается при оплате. Поэтому показываем order_id
    # (это и есть номер заказа, который мы передаём в FreeKassa, и по нему заказ
    # ищется в ЛК). После оплаты в остальных сообщениях будет и intid.
    try:
        _dbo = await fk_get_order(order_id)
        _fk_no = (_dbo or {}).get("fk_intid") or ""
    except Exception:
        _fk_no = ""
    _num_disp = _fk_no or order_id

    # Ссылка всегда на сумму без монеток — монетки применяются отдельной кнопкой
    pay_url = fk_pay_url(price_for_link, order_id) if price_for_link > 0 else None

    coins_line = f"\n🪙 Монетки: <b>−{coins_used}₽</b>" if coins_used > 0 else ""
    has_discount = promo_final and promo_final < p["price"]
    if coins_used > 0 or has_discount:
        price_line = f"<s>{p['price']}₽</s> → <b>{final_shop_price}₽</b>"
    else:
        price_line = f"<b>{p['price']}₽</b>"

    text = (
        f"🏦 <b>Оплата</b>\n\n"
        f"{tg_emoji(s)} <b>{tg_name(s['name'])} {tg_name(p['name'])}</b>\n"
        f"<blockquote>💵 Сумма: {price_line}{coins_line}\n"
        f"🧾 Номер заказа: <code>{tg_name(_num_disp)}</code></blockquote>\n\n"
        f"Выберите способ оплаты 👇"
    )
    shop_buttons = []
    if coins_used > 0 and final_shop_price == 0:
        # Полностью покрыто монетками
        shop_buttons.append([InlineKeyboardButton(
            text=f"🪙 Монетками · {coins_used}₽",
            callback_data=f"shop_full_coins:{key}:{plan_idx}:{coins_used}"
        )])
    elif coins_used > 0:
        # Частично монетками + остаток СБП/картой
        shop_buttons.append([InlineKeyboardButton(
            text=f"🪙 {coins_used}₽ + СБП {final_shop_price}₽",
            callback_data=f"shop_coins_sbp:{key}:{plan_idx}:{coins_used}"
        )])
        # «без монеток» = цена с учётом промокода, но без списания монеток.
        # Раньше тут стояла полная цена p['price'], из-за чего клиент с промокодом
        # платил больше, чем записано в заказе.
        shop_buttons.append([InlineKeyboardButton(text=f"СБП без монеток {price_for_link}₽", url=fk_pay_url(price_for_link, order_id), **pay_btn_kwargs())])
        shop_buttons.append([InlineKeyboardButton(text=f"Оплатить картой {price_for_link}₽", callback_data=f"shop_pay_card:{order_id}", icon_custom_emoji_id=_own_eid("p_card", "5357079680002310747"))])
    else:
        # Два способа: СБП (форма, работает сейчас) и Карта (через API)
        shop_buttons.append([InlineKeyboardButton(text=f"СБП · {price_for_link}₽", url=pay_url, **pay_btn_kwargs())])
        shop_buttons.append([InlineKeyboardButton(text=f"Оплатить картой {price_for_link}₽", callback_data=f"shop_pay_card:{order_id}", icon_custom_emoji_id=_own_eid("p_card", "5357079680002310747"))])

    kb = InlineKeyboardMarkup(inline_keyboard=shop_buttons + [
        [InlineKeyboardButton(
            text="✅ Я оплатил · написать",
            callback_data=f"shop_paid:{order_id}")],
        [InlineKeyboardButton(text="⬅️ Назад", callback_data=f"shop_confirm:{key}:{plan_idx}")],
    ])
    _client_pay_msg_id = None
    try:
        await cb.message.edit_text(text, reply_markup=kb, parse_mode="HTML")
        _client_pay_msg_id = cb.message.message_id
    except Exception:
        try:
            _m = await cb.message.answer(text, reply_markup=kb, parse_mode="HTML")
            _client_pay_msg_id = _m.message_id
        except Exception:
            pass
    # Сохраняем id сообщения оплаты у клиента — чтобы погасить кнопки после успешной оплаты
    if _client_pay_msg_id:
        try:
            pool_cm = await get_pool()
            async with pool_cm.acquire() as conn_cm:
                await conn_cm.execute(
                    "UPDATE fk_orders SET client_msg_id=$1 WHERE order_id=$2",
                    _client_pay_msg_id, order_id)
        except Exception:
            pass

    # Уведомить Александра - одно сообщение, которое обновится при оплате
    username = cb.from_user.username or cb.from_user.full_name
    try:
        # Номер заказа — в заголовке (#N), FreeKassa — отдельной строкой: раньше
        # «Номер заказа» дублировал технический id, а FreeKassa не было вовсе.
        _adm_text = (
            f"🛍 <b>Новый заказ {_onum_str}</b>\n\n"
            f"👤 {await _who_user(uid)}\n"
            f"📦 {tg_emoji(s)} {s['name']} {p['name']}\n"
            f"💵 Сумма: <b>{final_shop_price if final_shop_price > 0 else p['price']}₽</b>\n"
            f"💳 Способ: СБП\n"
            f"🆔 Заказ: <code>{order_id}</code>\n"
            + await fk_card_line(order_id)
            + f"\n⏳ <b>Статус: ожидает оплаты</b>"
            + await partner_tag(uid))
        admin_msg = await bot.send_message(ADMIN_ID, _adm_text, parse_mode="HTML")
        # Сохраняем message_id в БД для последующего редактирования
        pool2 = await get_pool()
        async with pool2.acquire() as conn2:
            await conn2.execute(
                "UPDATE fk_orders SET admin_msg_id=$1 WHERE order_id=$2",
                admin_msg.message_id, order_id
            )
        await admin_order_card_track(order_id, admin_msg.message_id, _adm_text)
    except Exception:
        pass
    await cb.answer()


@dp.callback_query(F.data.startswith("shop_paid:"))
async def shop_paid_forward(cb: CallbackQuery):
    """Клиент нажал «Я оплатил». В момент клика оплата обычно уже прошла — достаём
    номер FreeKassa (intid) и даём готовое сообщение Александру с этим номером."""
    order_id = cb.data.split(":", 1)[1]
    o = await fk_get_order(order_id) or {}
    _num = o.get("num")
    _fk = o.get("fk_intid") or ""
    pack = o.get("pack") or ""
    svc = ""; plan = ""
    if pack.startswith("shop:"):
        _pp = pack.split(":")
        _k = _pp[1] if len(_pp) > 1 else ""
        _idx = int(_pp[2]) if len(_pp) > 2 and _pp[2].isdigit() else 0
        _sc = SHOP_CATALOG.get(_k, {}) or {}
        svc = _sc.get("name", _k)
        _pl = _sc.get("plans", [])
        plan = _pl[_idx]["name"] if 0 <= _idx < len(_pl) else ""
    _onum = f"#{_num}" if _num else order_id
    _fk_line = f"\nНомер FreeKassa: {_fk}" if _fk else ""
    _txt = (f"Приветствую! Оплатил заказ {_onum}\n"
            f"Сервис: {svc}\nТариф: {plan}{_fk_line}\nID: {order_id}")
    import urllib.parse as _uq
    _url = f"https://t.me/{PERSONAL_USERNAME}?text={_uq.quote(_txt)}"
    _hint = ("Готово! Нажми кнопку — отправишь Александру подтверждение с номером платежа 👇"
             if _fk else
             "Нажми кнопку — отправишь Александру подтверждение оплаты 👇\n"
             "<i>(если оплата только что прошла, номер FreeKassa подтянется чуть позже)</i>")
    try:
        await cb.message.answer(
            _hint, parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="✍️ Отправить Александру", url=_url)]]))
    except Exception:
        pass
    await cb.answer()


@dp.callback_query(F.data.startswith("shop_pay_card:"))
async def shop_pay_card(cb: CallbackQuery):
    """Оплата картой (Card RUB, i=36) через FreeKassa API.
    Возвращает клиенту прямую ссылку на оплату картой; при ошибке показывает
    клиенту мягкое сообщение, а полный текст ошибки от FK шлёт админу."""
    order_id = cb.data.split(":", 1)[1]
    o = await fk_get_order(order_id) or {}
    amount = o.get("amount_rub")
    uid = o.get("user_id") or cb.from_user.id
    _pack = o.get("pack") or ""
    # Кнопка «Назад» — на экран подтверждения этого сервиса
    _back_cb = "back_main"
    if _pack.startswith("shop:"):
        _pp = _pack.split(":")
        if len(_pp) > 2:
            _back_cb = f"shop_confirm:{_pp[1]}:{_pp[2]}"
    if not amount or float(amount) <= 0:
        await cb.answer("Заказ не найден или уже оплачен", show_alert=True)
        return
    # Меняем ТЕКУЩЕЕ сообщение на «создаю…» (без нового сообщения)
    try:
        await cb.message.edit_text("⏳ Создаю ссылку на оплату картой...")
    except Exception:
        pass
    try:
        card_url = await fk_create_order(float(amount), order_id, int(uid), payment_id=36)
    except Exception as e:
        logging.error(f"shop_pay_card order={order_id}: {e}")
        # Клиенту — мягко (с возвратом к выбору), админу — точная ошибка FK
        try:
            await show_text(cb.message,
                "⚠️ Оплата картой временно недоступна. Пожалуйста, оплати через СБП.",
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                    [InlineKeyboardButton(text="⬅️ Назад к оплате", callback_data=_back_cb)]]))
        except Exception:
            pass
        try:
            await bot.send_message(
                ADMIN_ID,
                f"⚠️ <b>Ошибка оплаты картой (FK API)</b>\n"
                f"Заказ: <code>{order_id}</code>\nСумма: {amount}₽\n\n"
                f"<code>{str(e)[:900]}</code>",
                parse_mode="HTML")
        except Exception:
            pass
        await cb.answer()
        return
    _txt = (f"💳 <b>Оплата картой — {int(float(amount))}₽</b>\n\n"
            f"Заказ <code>{tg_name(order_id)}</code>\n\n"
            "<blockquote>Открой страницу оплаты и оплати картой Visa, Mastercard или МИР. "
            "Подписка активируется автоматически.</blockquote>")
    _kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Перейти к оплате картой", url=card_url, icon_custom_emoji_id=_own_eid("p_card", "5357079680002310747"))],
        [InlineKeyboardButton(text="✅ Я оплатил · написать", callback_data=f"shop_paid:{order_id}")],
        [InlineKeyboardButton(text="⬅️ Назад", callback_data=_back_cb)]])
    try:
        await cb.message.edit_text(_txt, reply_markup=_kb, parse_mode="HTML")
    except Exception:
        try:
            await cb.message.answer(_txt, reply_markup=_kb, parse_mode="HTML")
        except Exception:
            pass
    await cb.answer()


# ── ОПЛАТА МОНЕТКАМИ ──────────────────────────────────────────────────────────

@dp.callback_query(F.data.startswith("pay_coins:"))
async def pay_coins_credits(cb: CallbackQuery, state: FSMContext):
    parts = cb.data.split(":")
    key = parts[1]
    p = CREDIT_PACKS.get(key)
    if not p:
        await cb.answer("Пакет недоступен. " + RETRY_ADVICE, show_alert=True)
        return
    uid = cb.from_user.id
    # SECURITY: остаток к доплате считаем на сервере, не из callback_data.
    _data = await state.get_data()
    _promo_code = _data.get("promo_code")
    _price = p["price"]
    if _promo_code:
        _ok_p, _, _promo = await check_promo_for_user(_promo_code, uid)
        if _ok_p and _promo and _promo.get("kind") == "percent" and not _promo.get("service_key"):
            _price = max(1, int(p["price"] * (100 - _promo["value"]) / 100))
        else:
            _promo_code = None
    user_coins = await get_coins(uid)
    coins_used = min(int(user_coins), _price)
    rest = max(0, _price - coins_used)

    if rest == 0:
        _order_coins = f"cr_{uid}_{uuid.uuid4().hex}"
        # Списание и начисление — одной транзакцией, плюс ЗДЕСЬ ЖЕ фиксируем
        # применение промокода. Раньше полная оплата монетками применяла
        # скидку, но не записывала promo_uses: одноразовый код можно было
        # использовать сколько угодно раз. Внешний аудит 29.09.2026.
        _pool_cs = await get_pool()
        try:
            async with _pool_cs.acquire() as _c_cs:
                async with _c_cs.transaction():
                    if not await deduct_coins(uid, coins_used, conn=_c_cs):
                        raise _NoCoins()
                    await add_credits_batch(uid, p["credits"], source="purchase",
                                            days_valid=0, conn=_c_cs)
                    # The receipt needs a real order. Commit it with both balances,
                    # so a failed insert rolls back the debit and the credit grant.
                    await _c_cs.execute(
                        "INSERT INTO fk_orders (order_id,user_id,credits,amount_rub,pack,coins_spent,promo_code,status,paid_at,fulfilled_at) "
                        "VALUES ($1,$2,$3,0,$4,$5,$6,'paid',NOW(),NOW())",
                        _order_coins, uid, p['credits'], key, coins_used,
                        _promo_code.strip().upper() if _promo_code else None)
                    if _promo_code:
                        _ins_cs = await _c_cs.execute(
                            "INSERT INTO promo_uses (code, user_id) VALUES ($1, $2) "
                            "ON CONFLICT DO NOTHING", _promo_code.strip().upper(), uid)
                        if str(_ins_cs).split()[-1] == "1":
                            await _c_cs.execute(
                                "UPDATE promocodes SET used_count = used_count + 1 "
                                "WHERE code=$1", _promo_code.strip().upper())
        except _NoCoins:
            await cb.answer("Недостаточно монеток.", show_alert=True)
            return
        except Exception as _e_cs:
            logging.error(f"оплата монетками uid={uid}: {_e_cs}", exc_info=True)
            await cb.answer("Не получилось провести оплату. Попробуй ещё раз.",
                            show_alert=True)
            return
        await send_payment_receipt(_order_coins)
        new_cr = await get_credits(uid)
        new_coins = await get_coins(uid)
        await cb.message.edit_text(
            "\u2705 <b>\u041e\u043f\u043b\u0430\u0447\u0435\u043d\u043e \u043c\u043e\u043d\u0435\u0442\u043a\u0430\u043c\u0438!</b>\n\n"
            f"📦 {p['name']} - {p['credits']} кредитов\n"
            f"🪙 Списано: {coins_used}₽ монетками\n"
            f"💵 Баланс кредитов: <b>{new_cr} кр</b>\n"
            f"🪙 Баланс монеток: <b>{new_coins:.0f}₽</b>",
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [_eib("Главное меню", "back_main")],
            ])
        )
    else:
        import time as _t
        order_id = f"cr_{uid}_{int(_t.time())}{_rand_sfx()}"
        # Списание монеток, заказ и отметка coins_spent — одной транзакцией.
        # Раньше это были три отдельные операции: сбой после первой уносил
        # монетки без заказа, сбой после второй — оставлял заказ без отметки,
        # и фоновый возврат его не находил.
        # Повторный внешний аудит 29.09.2026, пункт №10.
        try:
            _pool_cs2 = await get_pool()
            async with _pool_cs2.acquire() as _c_cs2:
                async with _c_cs2.transaction():
                    if not await deduct_coins(uid, coins_used, conn=_c_cs2):
                        raise _NoCoins()
                    await _c_cs2.execute(
                        "INSERT INTO fk_orders (order_id, user_id, credits, amount_rub, pack, "
                        "coins_spent, promo_code) VALUES ($1,$2,$3,$4,$5,$6,$7) "
                        "ON CONFLICT (order_id) DO NOTHING",
                        order_id, uid, p["credits"], rest, key, coins_used,
                        _promo_code.strip().upper() if _promo_code else None)
        except _NoCoins:
            await cb.answer("Недостаточно монеток.", show_alert=True)
            return
        except Exception as _e_cs2:
            logging.error(f"pay_coins_credits: {_e_cs2}", exc_info=True)
            await cb.answer("Не получилось провести оплату. Попробуй ещё раз.",
                            show_alert=True)
            return
        pay_url = fk_pay_url(rest, order_id)
        await cb.message.edit_text(
            "\U0001fa99 <b>\u041c\u043e\u043d\u0435\u0442\u043a\u0438 \u043f\u0440\u0438\u043c\u0435\u043d\u0435\u043d\u044b!</b>\n\n"
            f"📦 {p['name']} - {p['credits']} кредитов\n"
            f"Заказ <code>{order_id}</code>\n"
            f"🪙 Списано монетками: <b>{coins_used}₽</b>\n"
            f"💵 Осталось доплатить: <b>{rest}₽</b> через СБП",
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text=f"СБП · {rest}₽", url=pay_url, **pay_btn_kwargs())],
                [InlineKeyboardButton(text="⬅️ Назад", callback_data="menu_buy")],
            ])
        )
    await cb.answer()


@dp.callback_query(F.data.startswith("shop_full_coins:"))
async def shop_full_coins(cb: CallbackQuery, state: FSMContext):
    parts = cb.data.split(":")
    key, plan_idx = parts[1], int(parts[2])
    if key == "telegram" and await gift_shop.enabled("premium"):
        return await shop_service(cb)
    s = SHOP_CATALOG.get(key)
    if not s or plan_idx >= len(s.get("plans", [])):
        await cb.answer("Тариф недоступен. " + RETRY_ADVICE, show_alert=True)
        return
    if is_sms_service(key, s.get("name", "")):
        await _sms_redirect(cb, key)
        return
    p = s["plans"][plan_idx]
    uid = cb.from_user.id
    # Цена ДЛЯ ЭТОГО клиента: у клиента партнёра — с наценкой.
    # Копируем тариф, чтобы не портить общий каталог в памяти.
    p = dict(p); p["price"] = await shop_price_for(uid, key, p.get("price", 0))
    # SECURITY: сумму к списанию считаем на сервере, не из callback_data.
    _data = await state.get_data()
    _promo_code = _data.get(f"shop_promo_{key}_{plan_idx}")
    required = p["price"]
    if _promo_code:
        _ok_p, _, _promo = await check_promo_for_user(_promo_code, uid)
        if _ok_p and _promo and _promo.get("kind") == "percent":
            required = max(1, int(p["price"] * (100 - _promo["value"]) / 100))
    user_coins = await get_coins(uid)
    if user_coins < required:
        await cb.answer("Недостаточно монеток.", show_alert=True)
        return
    coins_used = int(required)

    # ФИКСИРУЕМ ЗАКАЗ В БД. Раньше оплата монетками не создавала никакой записи:
    # единственным следом было сообщение админу — если оно терялось, клиент
    # оставался без подписки, а заказа не было ни в админке, ни в отчётах.
    # Списание монеток теперь в ТОЙ ЖЕ транзакции, что и заказ: раньше оно
    # коммитилось отдельно и раньше вставки, и сбой между ними уносил монетки
    # без заказа — вернуть их было не по чему, фоновый возврат ищет заказ.
    # Повторный внешний аудит 29.09.2026, пункт №10.
    import time as _t_fc
    order_id = f"shop_{uid}_{int(_t_fc.time())}{_rand_sfx()}"
    _onum = None
    _paid_ok = False
    try:
        _pool_fc = await get_pool()
        async with _pool_fc.acquire() as _c_fc:
            async with _c_fc.transaction():
                if not await deduct_coins(uid, coins_used, conn=_c_fc):
                    raise _NoCoins()
                _paid_ok = True
                # Заказ «ждёт оплаты» — ниже его проводит общая выдача
                # (deliver_coin_order), как после оплаты СБП. 30.11.2026
                await _c_fc.execute(
                    "INSERT INTO fk_orders (order_id, user_id, credits, amount_rub, pack, "
                    "coins_spent, promo_code) "
                    "VALUES ($1,$2,0,0,$3,$4,$5) ON CONFLICT (order_id) DO NOTHING",
                    order_id, uid, _pack_shop(key, plan_idx, p.get("name","")), coins_used,
                    (_promo_code.strip().upper() if _promo_code else None))
                # Промокод отмечаем ЗДЕСЬ: у заказа, оплаченного монетками,
                # вебхука не будет, а отметку ставил только он. Скидочный код
                # с лимитом применялся монетками без ограничений.
                if _promo_code:
                    await mark_promo_used(_promo_code, uid, _c_fc)
            # Оплата УЖЕ ЗАФИКСИРОВАНА: транзакция выше закоммичена. Номер
            # заказа — украшение, без него покажем order_id. Раньше ошибка
            # этого SELECT попадала во внешний except, и тот сообщал клиенту
            # «монетки не списаны, попробуй ещё раз» — хотя они списаны, и
            # клиент платил второй раз. Повторный аудит 30.09.2026, №32.
            try:
                _onum = await _c_fc.fetchval(
                    "SELECT num FROM fk_orders WHERE order_id=$1", order_id)
            except Exception as _e_num:
                logging.error(f"shop_full_coins: номер заказа {order_id} "
                              f"не прочитан (оплата прошла): {_e_num}")
                _onum = None
    except _NoCoins:
        await cb.answer("Недостаточно монеток.", show_alert=True)
        return
    except Exception as _e_fc:
        logging.error(f"shop_full_coins: не удалось записать заказ {order_id}: {_e_fc}")
        # Транзакция откатилась целиком — монетки НЕ списаны, клиент ничего
        # не потерял. Говорим ему об этом честно и выходим, а не делаем вид,
        # что заказ оформлен.
        try:
            await cb.answer("Не получилось провести оплату. Попробуй ещё раз.",
                            show_alert=True)
        except Exception:
            pass
        try:
            await bot.send_message(
                ADMIN_ID,
                f"🚨 <b>Оплата монетками не прошла</b>\n"
                f"👤 {await _who_user(uid)}  🪙 {coins_used}₽\n"
                f"📦 {key}:{plan_idx}\n<code>{_e_fc}</code>\n\n"
                f"Монетки не списаны — транзакция откатилась целиком.",
                parse_mode="HTML")
        except Exception:
            pass
        return
    if not _paid_ok:
        return

    new_coins = await get_coins(uid)
    try:
        await cb.message.edit_text(
            f"\U0001fa99 <b>Оплачено монетками!</b>\n\n"
            f"{tg_emoji(s)} <b>{s['name']} {p['name']}</b>\n"
            f"\U0001fa99 Списано: <b>{coins_used}\u20bd</b> · остаток: <b>{new_coins:.0f}\u20bd</b>\n"
            f"🧾 Заказ: <code>{('#' + str(_onum)) if _onum else order_id}</code>\n\n"
            f"Инструкция и активация придут следующим сообщением 👇",
            parse_mode="HTML")
    except Exception:
        pass
    # Та же выдача, что после оплаты СБП: коды, аккаунты, новый аккаунт и т.д.
    from common import deliver_coin_order
    await deliver_coin_order(order_id, uid, int(coins_used))
    await cb.answer()


@dp.callback_query(F.data.startswith("shop_coins_sbp:"))
async def shop_coins_sbp(cb: CallbackQuery, state: FSMContext):
    parts = cb.data.split(":")
    key, plan_idx = parts[1], int(parts[2])
    if key == "telegram" and await gift_shop.enabled("premium"):
        return await shop_service(cb)
    s = SHOP_CATALOG.get(key)
    if not s or plan_idx >= len(s.get("plans", [])):
        await cb.answer("Тариф недоступен. " + RETRY_ADVICE, show_alert=True)
        return
    if is_sms_service(key, s.get("name", "")):
        await _sms_redirect(cb, key)
        return
    p = s["plans"][plan_idx]
    uid = cb.from_user.id
    # Цена ДЛЯ ЭТОГО клиента: у клиента партнёра — с наценкой.
    # Копируем тариф, чтобы не портить общий каталог в памяти.
    p = dict(p); p["price"] = await shop_price_for(uid, key, p.get("price", 0))
    # SECURITY: монетки и доплату считаем на сервере, не из callback_data.
    _data = await state.get_data()
    _promo_code = _data.get(f"shop_promo_{key}_{plan_idx}")
    price_after_promo = p["price"]
    if _promo_code:
        _ok_p, _, _promo = await check_promo_for_user(_promo_code, uid)
        if _ok_p and _promo and _promo.get("kind") == "percent":
            price_after_promo = max(1, int(p["price"] * (100 - _promo["value"]) / 100))
    user_coins = await get_coins(uid)
    coins_used = int(min(user_coins, price_after_promo))
    rest = max(0, price_after_promo - coins_used)
    if coins_used <= 0:
        await cb.answer("Недостаточно монеток.", show_alert=True)
        return
    import time as _t
    order_id = f"shop_{uid}_{int(_t.time())}{_rand_sfx()}"
    pool = await get_pool()
    # Списание монеток и создание заказа — одной транзакцией: иначе при сбое
    # между ними монетки уходят, заказа нет, и возвращать не по чему.
    # Повторный внешний аудит 29.09.2026, пункт №10.
    try:
        async with pool.acquire() as conn:
            async with conn.transaction():
                if not await deduct_coins(uid, coins_used, conn=conn):
                    raise _NoCoins()
                # promo_code в заказе не сохранялся вовсе: вебхук его не видел,
                # отметку об использовании не ставил, и в отчётах скидка пропадала.
                await conn.execute(
                    "INSERT INTO fk_orders (order_id, user_id, credits, amount_rub, pack, "
                    "coins_spent, promo_code) "
                    "VALUES ($1, $2, $3, $4, $5, $6, $7) ON CONFLICT (order_id) DO NOTHING",
                    order_id, uid, 0, rest, _pack_shop(key, plan_idx, p.get("name","")), coins_used,
                    (_promo_code.strip().upper() if _promo_code else None)
                )
                try:
                    _onum = await conn.fetchval("SELECT num FROM fk_orders WHERE order_id=$1", order_id)
                except Exception:
                    _onum = None
    except _NoCoins:
        await cb.answer("Недостаточно монеток.", show_alert=True)
        return
    _onum_str = f"#{_onum}" if _onum else order_id
    pay_url = fk_pay_url(rest, order_id)
    username = cb.from_user.username or cb.from_user.full_name
    import urllib.parse
    msg_text = urllib.parse.quote(
        f"Привет! Оплатил заказ {_onum_str}\n"
        f"ID: {order_id}\n"
        f"Сервис: {s['name']}\nТариф: {p['name']}\n"
        f"Монетки: {coins_used}\u20bd + СБП: {rest}\u20bd"
    )
    await cb.message.edit_text(
        f"\U0001fa99 <b>Монетки применены!</b>\n\n"
        f"{tg_emoji(s)} <b>{tg_name(s['name'])} {tg_name(p['name'])}</b>\n"
        f"Заказ <code>{tg_name(_onum_str)}</code>\n"
        f"\U0001fa99 Монетками: <b>{coins_used}\u20bd</b>\n"
        f"\U0001f4b5 Доплата СБП: <b>{rest}\u20bd</b>\n\n"
        f"После оплаты напиши Александру \U0001f447",
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text=f"\U0001f3e6 СБП · {rest}₽", url=pay_url)],
            [InlineKeyboardButton(text="\u2705 Написать Александру", url=f"https://t.me/{PERSONAL_USERNAME}?text={msg_text}")],
            [InlineKeyboardButton(text="\u2b05\ufe0f Назад", callback_data=f"shop_confirm:{key}:{plan_idx}")],
        ])
    )
    try:
        _cs_text = (
            f"\U0001fa99 <b>Заказ (монетки + СБП)</b>\n\n"
            f"\U0001f464 {await _who_user(uid)}\n"
            f"\U0001f4e6 {tg_emoji(s)} {s['name']} {p['name']}\n"
            f"\U0001fa99 Монетки: {coins_used}\u20bd\n"
            f"\U0001f4b5 СБП: {rest}\u20bd\n"
            f"\U0001f194 Заказ: <code>{order_id}</code>\n"
            + await fk_card_line(order_id)
            + f"\n\u23f3 <b>Статус: ожидает оплаты</b>")
        _amsg_cs = await bot.send_message(ADMIN_ID, _cs_text, parse_mode="HTML")
        try:
            _pool_cs2 = await get_pool()
            async with _pool_cs2.acquire() as _c_cs:
                await _c_cs.execute(
                    "UPDATE fk_orders SET admin_msg_id=$1 WHERE order_id=$2",
                    _amsg_cs.message_id, order_id)
            await admin_order_card_track(order_id, _amsg_cs.message_id, _cs_text)
        except Exception:
            pass
    except Exception:
        pass
    await cb.answer()


@dp.callback_query(F.data.startswith("shop_pay_stars:"))
async def shop_pay_stars(cb: CallbackQuery):
    """Старые кнопки Stars больше не выставляют счета."""
    await cb.answer("Оплата звёздами отключена. Открой магазин и выбери другой способ оплаты.",
                    show_alert=True)


@dp.pre_checkout_query()
async def on_pre_checkout(pre_checkout: PreCheckoutQuery):
    """Не разрешаем новые списания по ранее отправленным Stars-счетам."""
    await pre_checkout.answer(
        ok=False,
        error_message="Оплата звёздами отключена. Открой магазин и выбери другой способ оплаты.")


@dp.message(F.successful_payment)
async def on_successful_payment(message: Message):
    """Единый обработчик Stars-платежей для магазина и пакетов кредитов."""
    payload = message.successful_payment.invoice_payload
    uid = message.from_user.id
    username = message.from_user.username or message.from_user.full_name
    # Один платёж — одна выдача. Раньше повторно доставленное сообщение
    # successful_payment начисляло кредиты ещё раз: ни charge_id, ни статуса
    # заказа здесь не было. Захватываем платёж по его идентификатору от
    # Telegram ДО любых начислений и выдач.
    from db import claim_stars_payment as _claim_stars
    _charge = getattr(message.successful_payment, "telegram_payment_charge_id", "") or ""
    _stars_amt = int(getattr(message.successful_payment, "total_amount", 0) or 0)

    # Захват платежа теперь делается ВНУТРИ транзакции выдачи, а не до неё.
    # Раньше он коммитился отдельно: падение между захватом и начислением —
    # и клиент остаётся без кредитов навсегда, потому что повтор отбивается
    # по charge_id. Повторный внешний аудит 29.09.2026, пункт №14.

    # === 1. Магазин подписок (shop:SERVICE:PLAN_IDX[:ОТПЕЧАТОК]) ===
    if payload.startswith("shop:"):
        parts = payload.split(":")
        key = parts[1] if len(parts) > 1 else ""
        try:
            plan_idx = int(parts[2]) if len(parts) > 2 else -1
        except Exception:
            plan_idx = -1
        _phash = parts[3] if len(parts) > 3 else ""
        s = SHOP_CATALOG.get(key)
        if not s:
            if await _claim_stars(_charge, uid, payload, _stars_amt):
                logging.error(f"stars: неизвестный сервис {key!r} payload={payload}")
            await _stars_manual_alert(uid, payload, _stars_amt,
                                      "сервиса нет в каталоге")
            return
        # Тариф ищем ПО ОТПЕЧАТКУ ИМЕНИ, а не по номеру позиции: счёт мог
        # пролежать неделю, а каталог за это время изменился. У старых
        # счетов отпечатка нет — для них остаётся номер, но уже с проверкой
        # границ: раньше выход за край ронял обработчик ДО захвата платежа,
        # и оплата пропадала бесследно. Аудит 30.09.2026, пункт №9.
        _plans = s.get("plans", []) or []
        p = None
        if _phash:
            for _i_pl, _p_pl in enumerate(_plans):
                if _plan_hash(_p_pl.get("name", "")) == _phash:
                    p, plan_idx = _p_pl, _i_pl
                    break
        elif 0 <= plan_idx < len(_plans):
            p = _plans[plan_idx]
        if not p:
            if await _claim_stars(_charge, uid, payload, _stars_amt):
                logging.error(f"stars: тариф не найден payload={payload}")
            await _stars_manual_alert(
                uid, payload, _stars_amt,
                "тариф удалён или переставлен" if _phash else "номер тарифа вне каталога")
            return

        # Подписка за Stars НЕ попадала в fk_orders вообще: её не было ни в
        # админке, ни в отчётах, ни в истории клиента — единственным следом
        # было сообщение владельцу, и если оно терялось, заказа не
        # существовало нигде. Теперь заказ пишется, и он же связывает платёж
        # с выдачей.
        import time as _t_st
        _order_st = f"shop_{uid}_{int(_t_st.time())}{_rand_sfx()}"
        try:
            _pool_st = await get_pool()
            async with _pool_st.acquire() as _c_st:
                async with _c_st.transaction():
                    if not await _claim_stars(_charge, uid, payload, _stars_amt, conn=_c_st):
                        logging.warning(f"stars: повтор платежа {_charge} uid={uid} — пропускаю")
                        return
                    await _c_st.execute(
                        "INSERT INTO fk_orders (order_id, user_id, credits, amount_rub, pack, "
                        "payment_method, status, paid_at) "
                        "VALUES ($1,$2,0,$3,$4,'stars','paid',NOW()) "
                        "ON CONFLICT (order_id) DO NOTHING",
                        _order_st, uid, int(p.get("price") or 0),
                        _pack_shop(key, plan_idx, p.get("name", "")))
                    from gpt_order_card import save as _save_receipt_setting
                    await _save_receipt_setting(_c_st, 'receipt_stars:' + _order_st, str(_stars_amt))
        except Exception as _e_st:
            logging.error(f"stars shop: заказ не записан {_order_st}: {_e_st}", exc_info=True)
            try:
                await bot.send_message(
                    ADMIN_ID,
                    f"🚨 <b>Stars: оплата получена, заказ НЕ записан</b>\n\n"
                    f"👤 {await _who_user(uid)}\n"
                    f"📦 {s['name']} {p['name']}\n"
                    f"⭐ {_stars_amt} Stars\n"
                    f"<code>{_e_st}</code>\n\nВыдай вручную.",
                    parse_mode="HTML")
            except Exception:
                pass
            return

        await send_payment_receipt(_order_st)
        await message.answer(
            f"✅ <b>Оплата прошла успешно!</b>\n\n"
            f"{tg_emoji(s)} <b>{s['name']} {p['name']}</b> - {p['stars']} ⭐\n\n"
            f"Отправьте скриншот оплаты Александру - он активирует подписку.\n\n"
            f"👇 Напишите напрямую:",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(
                    text="💬 Написать @neirosetkaalex",
                    url="https://t.me/" + PERSONAL_USERNAME + "?text=" + __import__('urllib.parse', fromlist=['quote']).quote(f'Приветствую! Оплатил через Telegram Stars\nСервис: {s["name"]}\nТариф: {p["name"]}')
                )],
                [_eib("Главное меню", "back_main")],
            ]),
            parse_mode="HTML"
        )
        try:
            await bot.send_message(
                ADMIN_ID,
                f"💰 <b>Stars оплачено!</b>\n\n"
                f"👤 {await _who_user(uid)}\n"
                f"📦 {tg_emoji(s)} {s['name']} {p['name']}\n"
                f"⭐ {p['stars']} Stars получено - активируй подписку!\n"
                f"🆔 <code>{_order_st}</code>",
                parse_mode="HTML"
            )
            # Выдача подписки за Stars — ручная, и «состоялась» она ровно
            # тогда, когда клиент получил инструкцию, а владелец — заказ.
            # Отметку ставим только после успешной отправки: иначе заказ
            # правильно попадёт в разбор «оплачено, но выдачи не было».
            await mark_stars_delivered(_charge)
            await _mark_order_fulfilled(_order_st)
        except Exception as _e_adm_st:
            logging.error(f"stars shop: не уведомил владельца {_order_st}: {_e_adm_st}")
        return

    # === 2. Пакеты кредитов (pack:KEY и stars:KEY:UID — оба ведут на пакет кредитов) ===
    if payload.startswith("pack:") or payload.startswith("stars:"):
        parts = payload.split(":")
        key = parts[1]
        p = CREDIT_PACKS.get(key)
        if not p:
            if await _claim_stars(_charge, uid, payload, _stars_amt):
                logging.error(f"stars: неизвестный пакет {key!r} payload={payload}")
            return

        # Захват платежа и начисление кредитов — ОДНОЙ транзакцией.
        try:
            _pool_pk = await get_pool()
            async with _pool_pk.acquire() as _c_pk:
                async with _c_pk.transaction():
                    if not await _claim_stars(_charge, uid, payload, _stars_amt, conn=_c_pk):
                        logging.warning(f"stars: повтор платежа {_charge} uid={uid} — пропускаю")
                        return
                    await add_credits_batch(uid, p["credits"], source="purchase",
                                            days_valid=0, conn=_c_pk)
                    # Отметка выдачи — В ЭТОЙ ЖЕ транзакции: для пакета
                    # кредитов начисление и есть выдача. Аудит 30.09.2026, №14.
                    await mark_stars_delivered(_charge, conn=_c_pk)

        except Exception as _e_pk:
            logging.error(f"stars pack: начисление не прошло uid={uid}: {_e_pk}", exc_info=True)
            try:
                await bot.send_message(
                    ADMIN_ID,
                    f"🚨 <b>Stars: оплата получена, кредиты НЕ начислены</b>\n\n"
                    f"👤 {await _who_user(uid)}\n"
                    f"📦 {p['name']} — {p['credits']} кр\n"
                    f"⭐ {_stars_amt} Stars\n"
                    f"<code>{_e_pk}</code>\n\nНачисли вручную.",
                    parse_mode="HTML")
            except Exception:
                pass
            return
        from payment_receipt import safe_stars_receipt
        await safe_stars_receipt(_charge, p["credits"], p["name"])
        await log_payment(uid, p["credits"], p["stars"], "stars")
        await process_referral_bonus(uid)
        cr = await get_credits(uid)
        await message.answer(
            f"🎉 <b>Оплата прошла успешно!</b>\n\n"
            f"➕ Начислено: <b>{p['credits']} кредитов</b>\n"
            f"💵 Баланс: <b>{cr} кредитов</b>\n\n"
            f"Можешь начинать генерацию! 🚀",
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="📷 Создать фото", callback_data="menu_image")],
                [InlineKeyboardButton(text="🎬 Создать видео", callback_data="menu_video")],
                [_eib("Главное меню", "back_main")],
            ])
        )
        try:
            await bot.send_message(
                ADMIN_ID,
                f"💰 <b>Stars: пакет кредитов куплен</b>\n\n"
                f"👤 {await _who_user(uid)}\n"
                f"📦 {p['name']} - {p['credits']} кр\n"
                f"⭐ {p['stars']} Stars",
                parse_mode="HTML"
            )
        except Exception:
            pass
        return

    # Payload не распознан — деньги получены, а что выдавать, неизвестно.
    # Записываем платёж (он останется без отметки выдачи) и зовём владельца.
    if await _claim_stars(_charge, uid, payload, _stars_amt):
        logging.error(f"stars: неизвестный payload {payload!r} uid={uid}")
        try:
            await bot.send_message(
                ADMIN_ID,
                f"🚨 <b>Stars: непонятный платёж</b>\n\n"
                f"👤 {await _who_user(uid)}\n"
                f"⭐ {_stars_amt} Stars\n"
                f"payload: <code>{payload}</code>\n\n"
                f"Бот не понял, что выдавать. Разберись вручную.",
                parse_mode="HTML")
        except Exception:
            pass


@dp.callback_query(F.data == "menu_ref")
async def menu_ref(cb: CallbackQuery):
    uid = cb.from_user.id
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            total_refs = await conn.fetchval("SELECT COUNT(*) FROM users WHERE referred_by=$1", uid) or 0
            paid_refs  = await conn.fetchval("SELECT COUNT(*) FROM users WHERE referred_by=$1 AND ref_bonus_paid=TRUE", uid) or 0
            earned_sum = await conn.fetchval(
                "SELECT COALESCE(SUM(CAST(SPLIT_PART(SPLIT_PART(data, 'credits=', 2), ' ', 1) AS INTEGER)), 0) "
                "FROM events WHERE user_id=$1 AND kind='batch_add_referral'", uid
            ) or 0
            # Последние 5 приглашённых - с защитой если колонки нет
            try:
                recent_refs = await conn.fetch(
                    """SELECT u.full_name, u.username, u.ref_bonus_paid,
                              u.created_at::date as joined
                       FROM users u WHERE u.referred_by=$1
                       ORDER BY u.created_at DESC LIMIT 5""",
                    uid
                )
            except Exception as ref_err:
                logging.warning(f"recent_refs query failed: {ref_err}")
                recent_refs = []
    except Exception as e:
        logging.error(f"menu_ref DB error uid={uid}: {e}")
        await cb.answer("Не удалось загрузить приглашения. " + RETRY_ADVICE, show_alert=True)
        return

    me = await bot.get_me()
    ref_link = f"https://t.me/{me.username}?start=ref_{uid}"
    user_coins = await get_coins(uid)

    # Текущий уровень и следующий бонус
    next_bonus = _ref_bonus_for_count(paid_refs)
    # Статус уровня
    if paid_refs < 5:
        tier = "🥉 Новичок"
        next_level_msg = f"До уровня 🥈 осталось: {5 - paid_refs}"
    elif paid_refs < 10:
        tier = "🥈 Активный"
        next_level_msg = f"До уровня 🥇 осталось: {10 - paid_refs}"
    elif paid_refs < 20:
        tier = "🥇 Опытный"
        next_level_msg = f"До уровня 💎 осталось: {20 - paid_refs}"
    elif paid_refs < 50:
        tier = "💎 Эксперт"
        next_level_msg = f"До уровня 👑 осталось: {50 - paid_refs}"
    else:
        tier = "👑 Топ-реферер"
        next_level_msg = "Максимальный уровень 🔥"

    # Строим список последних приглашённых
    friends_lines = []
    for i, r in enumerate(recent_refs, 1):
        name = tg_name(r["full_name"]) or "Пользователь"
        username = f" (@{r['username']})" if r["username"] else ""
        status = "✅ Купил" if r["ref_bonus_paid"] else "⏳ Не купил"
        joined = r["joined"].strftime("%d.%m") if r["joined"] else ""
        friends_lines.append(f"{i}. {name}{username} · {status} · {joined}")

    friends_block = ""
    if friends_lines:
        friends_block = "\n\n👥 <b>Последние приглашённые:</b>\n" + "\n".join(friends_lines)
    elif total_refs == 0:
        friends_block = "\n\n<i>Ты ещё никого не пригласил</i>"

    text = (
        f"\U0001f91d <b>Пригласить друга</b>\n\n"
        f"<b>Твой уровень: {tier}</b>\n"
        f"<b>За друга сейчас: +{next_bonus} кредитов</b>\n\n"
        f"<b>🎖 Уровни и бонусы:</b>\n"
        f"🥉 1-4 друга · +200 кр\n"
        f"🥈 5-9 друзей · +250 кр\n"
        f"🥇 10-19 друзей · +300 кр\n"
        f"💎 20-49 друзей · +325 кр\n"
        f"👑 50+ друзей · +350 кр\n\n"
        f"❓ <b>Как работает:</b>\n"
        f"1\u20e3 Поделись своей ссылкой\n"
        f"2\u20e3 Друг регистрируется и получает +{REF_WELCOME_CREDITS} кр\n"
        f"3\u20e3 Друг делает первую покупку → тебе кредиты по уровню\n"
        f"    <b>+ кешбэк {COINS_REF_PERCENT * 100:g}% монетками</b> 🪙 с первой покупки\n"
        f"4\u20e3 С каждой следующей покупки друга — <b>{COINS_REF_REPEAT_PERCENT * 100:g}% монетками</b> 🪙\n"
        f"<i>Бонусные кредиты действуют 30 дней и начисляются только за первую покупку.</i>\n"
        f"<i>Монетки можно тратить на любые покупки в боте</i>\n\n"
        f"\U0001f4ca <b>Твоя статистика:</b>\n"
        f"\U0001f465 Приглашено: <b>{total_refs}</b>\n"
        f"\U0001f4b0 Купили: <b>{paid_refs}</b>\n"
        f"\U0001f381 Кредитов заработано: <b>{earned_sum} кр</b>\n"
        f"🪙 Монеток на балансе: <b>{user_coins:.0f}₽</b>\n"
        f"<i>{next_level_msg}</i>"
        f"{friends_block}\n\n"
        f"\U0001f517 <b>Твоя ссылка:</b>\n"
        f"<code>{ref_link}</code>\n\n"
        f"<i>Нажми на ссылку чтобы скопировать и отправь другу</i>"
    )
    await show_text(cb.message, text, reply_markup=InlineKeyboardMarkup(inline_keyboard=[
        [_eib("Главное меню", "back_main")],
    ]))
    await cb.answer()


@dp.callback_query(F.data == "menu_balance")
async def menu_balance(cb: CallbackQuery):
    cr = await get_credits(cb.from_user.id)

    from config import DISABLED_MODELS
    gpt_keys  = ["gptimg_fast", "gptimg_std", "gptimg_pro"]
    nano_keys = ["nb_flash", "nb_2", "nb_pro"]
    fal_img_keys = ["flux_pro", "ideogram_v3"]
    vid_keys  = ["vid_lite", "vid_fast", "vid_pro"]
    kling_keys = ["kling_turbo", "kling_4", "kling_pro"]

    def model_line(k, d):
        m = d[k]
        icon = "🔹" if cr >= m['credits'] else "🔸"
        return f"{icon} <b>{m['name']}</b> - <i>{m['credits']} кр</i>"

    # Выключенные модели (в т.ч. отключённый Google Imagen 4) не показываем
    img_lines  = [model_line(k, IMAGE_MODELS) for k in gpt_keys if k in IMAGE_MODELS and k not in DISABLED_MODELS]
    nano_lines = [model_line(k, IMAGE_MODELS) for k in nano_keys if k in IMAGE_MODELS and k not in DISABLED_MODELS]
    fal_img_lines = [model_line(k, IMAGE_MODELS) for k in fal_img_keys if k in IMAGE_MODELS and k not in DISABLED_MODELS]
    vid_lines  = [model_line(k, VIDEO_MODELS) for k in vid_keys  if k in VIDEO_MODELS and k not in DISABLED_MODELS]
    kling_lines = [model_line(k, VIDEO_MODELS) for k in kling_keys if k in VIDEO_MODELS and k not in DISABLED_MODELS]

    text = (
        f"💵 <b>Баланс: {cr} кредитов</b>\n\n"
        f"<b>Доступные модели:</b>\n\n"
        f"🤖 <b>GPT IMAGE 2</b>\n" + "\n".join(img_lines) + "\n\n"
        f"🍌 <b>NANO BANANA</b>\n" + "\n".join(nano_lines) + "\n\n"
        f"🎨 <b>FLUX &amp; IDEOGRAM</b>\n" + "\n".join(fal_img_lines) + "\n\n"
        f"🎥 <b>GEMINI OMNI</b>\n" + "\n".join(vid_lines) + "\n\n"
        f"🎞 <b>KLING</b>\n" + "\n".join(kling_lines) + "\n\n"
        f"<i>🔹 доступно · 🔸 нужно пополнить</i>"
    )
    await show_text(cb.message, text, reply_markup=kb_buy())
    await cb.answer()


@dp.callback_query(F.data == "payment_issue")
async def payment_issue_handler(cb: CallbackQuery):
    """Клиент жалуется что оплатил но кредиты не пришли. 
    
    Шаги:
    1. Сразу запускаем авто-проверку pending заказов этого юзера через FK API
    2. Если нашли оплаченный - зачисляем
    3. Если не нашли - алертим админа и просим клиента подождать"""
    uid = cb.from_user.id
    await cb.answer()
    
    # Промежуточное сообщение
    waiting_msg = await cb.message.answer(
        "⏳ <b>Проверяю твои платежи...</b>\n\n"
        "<i>Это займёт несколько секунд</i>",
        parse_mode="HTML"
    )

    # 1. Ищем pending заказы этого юзера за последний час
    recovered_count = 0
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            pending_rows = await conn.fetch(
                "SELECT order_id, user_id, credits, amount_rub, payment_method, promo_code "
                "FROM fk_orders "
                "WHERE user_id = $1 "
                "  AND status = 'pending' "
                "  AND created_at > NOW() - INTERVAL '24 hours' "
                "ORDER BY created_at DESC",
                uid
            )

        # 2. Для каждого - спрашиваем FK
        for row in pending_rows:
            order_id = row["order_id"]
            try:
                fk_status = await fk_check_order_status(order_id)
                if fk_status and fk_status.get("status") == "paid":
                    payment = {
                        "user_id": row["user_id"],
                        "credits": row["credits"],
                        "amount":  row["amount_rub"],
                        "promo_code": row["promo_code"],
                    }
                    success = await fk_credit_paid_order(order_id, payment, source="auto_check")
                    if success:
                        recovered_count += 1
            except Exception as e:
                logging.error(f"payment_issue check error for {order_id}: {e}")

        # 3. Удаляем промежуточное сообщение
        try:
            await waiting_msg.delete()
        except Exception:
            pass

        if recovered_count > 0:
            await cb.message.answer(
                f"✅ <b>Найдено и зачислено!</b>\n\n"
                f"Восстановили {recovered_count} оплачен{'ный' if recovered_count == 1 else 'ных'} "
                f"заказ{'' if recovered_count == 1 else 'ов'}. Проверь баланс - кредиты на месте 🎉\n\n"
                f"<i>Извини за неудобство 🙏</i>",
                parse_mode="HTML"
            )
        else:
            # Платёж не нашли - алертим админа и просим клиента подождать
            try:
                user_info = await get_user(uid)
                username = (user_info.get("username") or "").strip() if user_info else ""
                full_name = (user_info.get("full_name") or "").strip() if user_info else ""
                # Имя клиента вставляется в HTML-сообщение. Без экранирования
                # один «<» в имени заставляет Telegram отклонить сообщение
                # целиком, и заказ до владельца не доходит. Аудит 29.09.2026.
                user_label = await _who_user(uid)

                pending_count = len(pending_rows) if pending_rows else 0
                pending_info = f"\nPending заказов в БД: <b>{pending_count}</b>" if pending_count else ""

                await bot.send_message(
                    ADMIN_ID,
                    f"📩 <b>Заявка на проверку платежа</b>\n\n"
                    f"👤 {user_label} ({await _who_user(uid)})\n"
                    f"⏰ {_time_module.strftime('%d.%m %H:%M')}{pending_info}\n\n"
                    f"<i>Авто-проверка не нашла оплаченных заказов. "
                    f"Возможно клиент платил через FK без orderId или платёж ещё в обработке.</i>\n\n"
                    f"Проверь личный кабинет FreeKassa или попроси у клиента чек.",
                    parse_mode="HTML"
                )
            except Exception as e:
                logging.error(f"payment_issue admin notify: {e}")

            await cb.message.answer(
                "🔍 <b>Не нашёл оплаченных заказов на твоём аккаунте за последние 24 часа.</b>\n\n"
                "Возможные причины:\n"
                "• Платёж ещё в обработке у банка (это занимает до 30 минут)\n"
                "• Оплата была через ссылку без привязки к аккаунту\n\n"
                "Я уже сообщил администратору о твоей заявке - он проверит и зачислит вручную "
                "в течение 30 минут.\n\n"
                "Если срочно - напиши @neirosetkaalex с чеком об оплате 🙏",
                parse_mode="HTML",
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                    [InlineKeyboardButton(text="⬅️ К пакетам", callback_data="menu_buy")],
                    [_eib("Главное меню", "back_main")],
                ])
            )
    except Exception as e:
        logging.error(f"payment_issue handler error: {e}")
        try:
            await waiting_msg.delete()
        except Exception:
            pass
        await cb.message.answer(
            "Не удалось проверить оплату. " + RETRY_ADVICE, parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [_eib("Главное меню", "back_main")],
            ])
        )


@dp.callback_query(F.data == "menu_buy")
async def menu_buy(cb: CallbackQuery):
    cr = await get_credits(cb.from_user.id)
    _pack_fallbacks = {"p15": "🎯", "p25": "🥉", "p50": "🥈", "p150": "🏅", "p500": "🥇", "p1200": "💎"}
    lines = [f"<b>Баланс: {cr} кр</b> · выбери пакет"]
    for key, p in CREDIT_PACKS.items():
        raw_name = p['name'].split(' ', 1)[-1] if ' ' in p['name'] else p['name']
        ename = tg_emoji_ui(f"pack_{key}", _pack_fallbacks.get(key, ""))
        lines.append(
            f"{ename} <b>{tg_name(raw_name)} · {p['credits']} кр · {p['price']} ₽</b>\n"
            f"<i>{tg_name(p['desc'])}</i>"
        )
    text = "\n\n".join(lines)
    await show_text(cb.message, text, reply_markup=kb_buy())
    await cb.answer()


@dp.callback_query(F.data.startswith("buy:"))
async def buy_pack(cb: CallbackQuery, state: FSMContext):
    if await state.get_state() == PromoState.waiting_code.state:
        await state.set_state(None)
    uid = cb.from_user.id
    # Блокировка распространяется и на покупку - иначе заблокированный мог бы купить пакет
    if not await check_not_blocked(cb, uid):
        return
    key = cb.data.split(":")[1]
    p = CREDIT_PACKS.get(key)
    if not p:
        await cb.answer("Пакет не найден, попробуй открыть меню заново", show_alert=True)
        return
    data = await state.get_data()
    promo_code = data.get("promo_code")
    promo_discount = 0
    promo_text = ""

    if promo_code:
        ok_p, _, promo = await check_promo_for_user(promo_code, uid)
        # Код, привязанный к сервису магазина, на пакеты кредитов не действует.
        if ok_p and promo["kind"] == "percent" and not promo.get("service_key"):
            promo_discount = promo["value"]
            promo_text = f"\n🎟 Промокод <code>{tg_name(promo_code)}</code>: -{promo_discount}%"

    base_price = p["price"]
    final_price = max(1, int(base_price * (100 - promo_discount) / 100)) if promo_discount > 0 else base_price

    _pack_raw_name = p['name'].split(' ', 1)[-1] if ' ' in p['name'] else p['name']
    _pack_orig_emoji = p['name'].split(' ', 1)[0] if ' ' in p['name'] else ""
    _pack_ename = tg_emoji_ui(f"pack_{key}", _pack_orig_emoji)
    msg = (
        f"{_pack_ename} {tg_name(_pack_raw_name)} · <b>{tg_name(p.get('badge'))}</b>\n\n"
        f"💎 <b>{p['credits']} кредитов</b>\n"
    )
    if promo_discount > 0:
        msg += f"💰 Цена: <s>{base_price}₽</s> <b>{final_price}₽</b>{promo_text}\n\n"
    else:
        msg += f"💰 Цена: <b>{final_price}₽</b>\n\n"
    msg += (
        f"<blockquote>{tg_name(p['desc'])}</blockquote>\n\n"
        f"Выбери способ оплаты:"
    )

    # Показываем кнопку монеток если есть баланс
    user_coins = await get_coins(cb.from_user.id)
    rows = []
    if user_coins >= 1:
        coins_cover = min(user_coins, final_price)
        rest = max(0, final_price - int(coins_cover))
        if rest == 0:
            rows.append([InlineKeyboardButton(
                text=f"🪙 Монетками · {int(coins_cover)}₽",
                callback_data=f"pay_coins:{key}:0"
            )])
        else:
            rows.append([InlineKeyboardButton(
                text=f"🪙 {int(coins_cover)}₽ + СБП {rest}₽",
                callback_data=f"pay_coins:{key}:{rest}"
            )])
    rows.append([InlineKeyboardButton(text=f"СБП · {final_price}₽", callback_data=f"payfk:{key}:sbp", **pay_btn_kwargs())])
    if not promo_code:
        rows.append([InlineKeyboardButton(text="🎟 Применить промокод", callback_data=f"promo_apply:{key}")])
    else:
        rows.append([InlineKeyboardButton(text="❌ Убрать промокод", callback_data=f"promo_remove:{key}")])
    rows.append([InlineKeyboardButton(text="‹ Назад к пакетам", callback_data="menu_buy")])
    rows.append([_eib("Главное меню", "back_main")])

    await state.update_data(promo_pack=key, promo_final_price=final_price)

    await show_text(cb.message, msg, reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
                    edit=getattr(cb, "edit_card", True))
    await cb.answer()


@dp.callback_query(F.data.startswith("promo_apply:"))
async def promo_apply(cb: CallbackQuery, state: FSMContext):
    key = cb.data.split(":")[1]
    await state.update_data(promo_pack=key)
    await state.set_state(PromoState.waiting_code)
    await show_text(cb.message,
        "🎟 <b>Введи промокод:</b>\n\n"
        "<blockquote>Отправь код одним сообщением, например <code>NEWYEAR25</code>.</blockquote>",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="Отмена", callback_data=f"buy:{key}")],
        ]),
        parse_mode="HTML"
    )
    await cb.answer()


@dp.message(PromoState.waiting_code)
async def promo_code_input(message: Message, state: FSMContext):
    uid = message.from_user.id
    # Заблокированные не могут применять промокоды (иначе можно фармить)
    if not await check_not_blocked(message, uid):
        await state.clear()
        return
    code = (message.text or "").strip().upper()
    data = await state.get_data()
    key = data.get("promo_pack")

    ok, msg_err, promo = await check_promo_for_user(code, uid)
    if not ok:
        await message.answer(f"❌ {tg_name(msg_err)}", parse_mode="HTML")
        return

    if promo["kind"] == "percent" and promo.get("service_key"):
        # Скидка привязана к сервису магазина (ChatGPT, App Store…) — на
        # пакеты кредитов не действует. Раньше применялась. 08.10.2026
        _svcn = (SHOP_CATALOG.get(promo["service_key"], {}) or {}).get("name", promo["service_key"])
        await message.answer(f"❌ Этот промокод действует только для {tg_name(_svcn)}", parse_mode="HTML")
        return

    if promo["kind"] == "percent":
        # Сохраняем код в state - применится при оплате
        await state.update_data(promo_code=code)
        await state.set_state(None)
        await message.answer(
            f"✅ Промокод <code>{tg_name(code)}</code> применён: скидка <b>{promo['value']}%</b>\n\n"
            f"Возвращаемся к выбору оплаты...",
            parse_mode="HTML"
        )
        # Перерисовываем окно покупки
        class _FakeCB:
            def __init__(self, msg, uid):
                self.edit_card = False  # Промокод прислал клиент. Его сообщение не редактируем.
                self.message = msg
                self.from_user = type("U", (), {"id": uid})
                self.data = f"buy:{key}"
            async def answer(self, *a, **k): pass
        fake = _FakeCB(message, uid)
        await buy_pack(fake, state)
    elif promo["kind"] == "credits":
        # Начисляем кредиты сразу
        ok_r, msg_ok = await redeem_promo(code, uid)
        await state.clear()
        if ok_r:
            cr = await get_credits(uid)
            await message.answer(
                f"🎉 {msg_ok}\n\n💵 Баланс: <b>{cr} кредитов</b>",
                parse_mode="HTML"
            )
        else:
            await message.answer(f"❌ {msg_ok}")


@dp.callback_query(F.data.startswith("promo_remove:"))
async def promo_remove(cb: CallbackQuery, state: FSMContext):
    await state.update_data(promo_code=None)
    await buy_pack(cb, state)


@dp.callback_query(F.data.startswith("payfk:"))
async def pay_fk(cb: CallbackQuery, state: FSMContext):
    """Оплата через FreeKassa - Card RUB API (id=36) или СБП (id=42)."""
    parts = cb.data.split(":")
    key = parts[1]
    method = parts[2] if len(parts) > 2 else "sbp"
    p = CREDIT_PACKS.get(key)
    if not p:
        await cb.answer("Пакет не найден, открой меню заново", show_alert=True)
        return
    uid = cb.from_user.id

    # Применённый промокод (если есть)
    data = await state.get_data()
    promo_code = data.get("promo_code")
    amount = p["price"]
    if promo_code:
        ok_p, _, promo = await check_promo_for_user(promo_code, uid)
        if ok_p and promo["kind"] == "percent" and not promo.get("service_key"):
            amount = max(1, int(p["price"] * (100 - promo["value"]) / 100))
        else:
            promo_code = None

    import time as _time
    order_id = f"{uid}_{int(_time.time())}{_rand_sfx()}"

    pending_fk_payments[order_id] = {
        "user_id": uid,
        "credits": p["credits"],
        "amount": amount,
        "pack": key,
        "promo_code": promo_code,
    }
    # Сохраняем в БД - не потеряется при перезапуске
    try:
        await fk_save_order(
            order_id, uid, p["credits"], int(amount), key,
            payment_method=method,
            promo_code=promo_code
        )
    except Exception as _db_err:
        logging.error(f"pay_fk: fk_save_order failed: {_db_err}")
        # Заказ остался ТОЛЬКО в памяти процесса: после деплоя/рестарта оплата
        # придёт на «несуществующий» заказ и кредиты не зачислятся автоматически.
        # Раньше это было тихо — теперь сразу пишем админу.
        try:
            await bot.send_message(
                ADMIN_ID,
                f"🚨 <b>Заказ НЕ записан в БД</b>\n\n"
                f"👤 {await _who_user(uid)}\n💎 {p['credits']} кр · {amount}₽\n"
                f"🆔 <code>{order_id}</code>\n\n"
                f"Если клиент оплатит, а бот перезапустится — начисли вручную: "
                f"<code>/credit {order_id}</code>\n<code>{_db_err}</code>",
                parse_mode="HTML")
        except Exception:
            pass
        # И ПРЕКРАЩАЕМ оформление. Раньше ссылка выдавалась всё равно, и
        # проблема была не только «после рестарта»: fk_mark_paid не находит
        # строку, возвращает «не обновлено», и зачисления не происходит уже
        # при первом же вебхуке. Клиент платил в никуда. Внешний аудит
        # 29.09.2026. Лучше честный отказ, чем принятые деньги без товара.
        pending_fk_payments.pop(order_id, None)
        try:
            await show_text(cb.message,
                "\u26a0\ufe0f <b>Не получилось создать счёт</b>\n\n"
                + RETRY_ADVICE,
                parse_mode="HTML")
        except Exception:
            pass
        return

    wait_msg = None
    try:
        wait_msg = await show_text(cb.message, "⏳ Создаю ссылку на оплату…")
    except Exception:
        pass
    try:
        if method == "card":
            # Card RUB API - пробуем через API (id=36), при ошибке - форма с i=36
            try:
                pay_url = await fk_create_order(amount, order_id, uid, payment_id=36)
                label = "💳 Оплатить картой"
            except Exception as api_err:
                logging.warning(f"Card API failed ({api_err}), falling back to form")
                pay_url = fk_pay_url(amount, order_id, method_id="36")
                label = "💳 Оплатить картой"
        else:
            # СБП - стандартная форма (работает без API)
            pay_url = fk_pay_url(amount, order_id)
            label = "Оплатить через СБП"

        # Уведомляем админа ПЕРВЫМ - до показа URL пользователю,
        # чтобы admin_msg_id точно сохранился до возможного вебхука об оплате
        # (после этого блока запустим мониторинг)
        try:
            username = cb.from_user.username or cb.from_user.full_name
            _cr_text = (
                f"\U0001f4b0 <b>\u041d\u043e\u0432\u044b\u0439 \u0437\u0430\u043a\u0430\u0437</b>\n\n"
                f"\U0001f464 {await _who_user(uid)}\n"
                f"\U0001f4e6 {p['credits']} \u043a\u0440\u0435\u0434\u0438\u0442\u043e\u0432\n"
                f"\U0001f4b5 \u0421\u0443\u043c\u043c\u0430: <b>{amount}\u20bd</b>\n"
                f"💳 \u0421\u043f\u043e\u0441\u043e\u0431: {'Карта' if method == 'card' else 'СБП'}\n"
                f"\U0001f194 \u0417\u0430\u043a\u0430\u0437: <code>{order_id}</code>\n"
                + await fk_card_line(order_id)
                + f"\n\u23f3 <b>\u0421\u0442\u0430\u0442\u0443\u0441: \u043e\u0436\u0438\u0434\u0430\u0435\u0442 \u043e\u043f\u043b\u0430\u0442\u044b</b>")
            admin_msg = await bot.send_message(ADMIN_ID, _cr_text, parse_mode="HTML")
            pool3 = await get_pool()
            async with pool3.acquire() as conn3:
                await conn3.execute(
                    "UPDATE fk_orders SET admin_msg_id=$1 WHERE order_id=$2",
                    admin_msg.message_id, order_id
                )
            await admin_order_card_track(order_id, admin_msg.message_id, _cr_text)
        except Exception as _adm_err:
            logging.error(f"pay_fk admin notify error: {_adm_err}")

        # Показываем платёжную ссылку пользователю ПОСЛЕ сохранения admin_msg_id
        await show_text(wait_msg or cb.message,
            f"<b>{p['credits']} кредитов · {amount} ₽</b>\n"
            f"Заказ <code>{order_id}</code>\n\n"
            f"<blockquote>1. Нажми «{label}» и оплати счёт.\n"
            "2. Вернись в бот. Кредиты обычно приходят за 5–30 секунд.\n"
            "3. Если баланс не изменился, нажми «Проверить оплату».</blockquote>",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text=label, url=pay_url, **(pay_btn_kwargs() if method != "card" else {}))],
                [InlineKeyboardButton(text="🔍 Проверить оплату", callback_data=f"check_pay:{order_id}")],
                [_eib("Главное меню", "back_main")],
            ]),
            parse_mode="HTML"
        )

        # Запускаем мониторинг ПОСЛЕ того как admin_msg_id уже сохранён
        asyncio.create_task(fk_monitor_order(order_id))

    except Exception as e:
        logging.error(f"pay_fk error: {e}")
        try:
            await show_text(wait_msg or cb.message, "Не удалось создать ссылку на оплату. " + RETRY_ADVICE,
                            reply_markup=kb_buy())
        except Exception:
            pass
        pending_fk_payments.pop(order_id, None)
    finally:
        await cb.answer()


def _credited_keyboard():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🖼️ Создать фото", callback_data="menu_image"),
         InlineKeyboardButton(text="🎬 Создать видео", callback_data="menu_video")],
        [InlineKeyboardButton(text="🧾 Покупки", callback_data="profile_history")],
        [InlineKeyboardButton(text="‹ Главное меню", callback_data="back_main")],
    ])



@dp.callback_query(F.data.startswith("check_pay:"))
async def check_pay_handler(cb: CallbackQuery):
    """Клиент нажал 'Проверить оплату' - мгновенная проверка конкретного заказа."""
    order_id = cb.data.split(":", 1)[1]
    uid = cb.from_user.id

    await cb.answer("Проверяю...")
    # При обновлении статуса оставляем ссылку на тот же счёт.
    markup = getattr(cb.message, "reply_markup", None)
    pay_rows = [[button] for row in (markup.inline_keyboard if markup else [])
                for button in row if getattr(button, "url", None)]

    try:
        # 1. Достаём заказ из БД
        db_order = (await fk_get_order(order_id, uid=uid) if order_id.startswith("gft_")
                    else await fk_get_order(order_id))
        if not db_order:
            await show_text(cb.message,
                "❌ Заказ не найден в системе.\n\n"
                "Если ты только что создал ссылку - попробуй через 30 секунд.\n"
                "Если ссылка была давно - создай новую через 💵 Баланс.",
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                    [InlineKeyboardButton(text="💵 К пакетам", callback_data="menu_buy")],
                ])
            )
            return

        # 2. Проверка что это заказ этого юзера (защита)
        if db_order["user_id"] != uid:
            await show_text(cb.message, "⚠️ Этот заказ принадлежит другому аккаунту.")
            return

        if order_id.startswith("gft_"):
            if (db_order.get("pack") or "").startswith("gft:payment_card:"):
                from handlers_cards import check_payment
                return await check_payment(cb, db_order, order_id)
            from handlers_giftapi import payment_status
            return await payment_status(cb, db_order, order_id)

        # 3. Уже оплачен?
        if db_order["status"] == "paid":
            cr = await get_credits(uid)
            await show_text(cb.message,
                f"✅ <b>Оплата уже зачислена!</b>\nЗаказ <code>{tg_name(order_id)}</code>\n\n"
                f"💵 Текущий баланс: <b>{cr} кредитов</b>",
                parse_mode="HTML",
                reply_markup=_credited_keyboard(),
            )
            return

        # 4. Спрашиваем FK API
        fk_status = await fk_check_order_status(order_id)

        if fk_status and fk_status.get("status") == "paid":
            # Зачисляем!
            payment = {
                "user_id": db_order["user_id"],
                "credits": db_order["credits"],
                "amount":  db_order["amount_rub"],
                "promo_code": db_order.get("promo_code"),
            }
            success = await fk_credit_paid_order(order_id, payment, source="manual_check", checked=fk_status)
            if success:
                cr = await get_credits(uid)
                await show_text(cb.message,
                    f"🎉 <b>Оплата найдена и зачислена!</b>\nЗаказ <code>{tg_name(order_id)}</code>\n\n"
                    f"➕ Начислено: <b>{db_order['credits']} кредитов</b>\n"
                    f"💵 Баланс: <b>{cr} кредитов</b>",
                    parse_mode="HTML",
                    reply_markup=_credited_keyboard(),
                )
            elif (await fk_get_order(order_id) or {}).get("status") == "paid":
                cr = await get_credits(uid)
                await show_text(cb.message,
                    f"✅ Оплата уже зачислена. Заказ <code>{tg_name(order_id)}</code>\n"
                    f"Текущий баланс: <b>{cr} кр</b>",
                    reply_markup=_credited_keyboard(),
                )
            else:
                short = fk_amount_short(float(fk_status.get("amount") or 0), float(payment["amount"]))
                reason = ("Сумма платежа меньше суммы счёта." if short
                          else "Не удалось подтвердить зачисление.")
                await show_text(cb.message,
                    f"⚠️ {reason}\nЗаказ <code>{tg_name(order_id)}</code>\n\n"
                    "Не плати повторно. Проверь через минуту. Если кредиты не пришли, "
                    "нажми «Сообщить об оплате» и приложи чек.",
                    reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                        *pay_rows,
                        [InlineKeyboardButton(text="🔄 Проверить ещё раз", callback_data=f"check_pay:{order_id}")],
                        [InlineKeyboardButton(text="📩 Сообщить об оплате", callback_data=f"report_pay:{order_id}")],
                    ]))
        else:
            # Платёж не найден или ещё не прошёл

            status_label = ""
            if fk_status:
                if fk_status.get("status") == "failed":
                    status_label = "\n\n<b>Статус в FreeKassa:</b> платёж отклонён"
                elif fk_status.get("status") == "new":
                    status_label = "\n\n<b>Статус в FreeKassa:</b> ожидает оплаты"

            await show_text(cb.message,
                f"⏳ <b>Платёж пока не виден.</b>{status_label}\n"
                f"Заказ <code>{tg_name(order_id)}</code>\n\n"
                "<blockquote>Если уже оплатил, подожди 30–60 секунд и проверь ещё раз. "
                "Обработка в банке может занять до 30 минут.\n"
                "Если деньги списаны, а кредиты не пришли, нажми «Сообщить об оплате».</blockquote>",
                parse_mode="HTML",
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                    *pay_rows,
                    [InlineKeyboardButton(text="🔄 Проверить ещё раз", callback_data=f"check_pay:{order_id}")],
                    [InlineKeyboardButton(text="📩 Сообщить об оплате", callback_data=f"report_pay:{order_id}")],
                    [InlineKeyboardButton(text="‹ Назад к пакетам", callback_data="menu_buy")],
                    [InlineKeyboardButton(text="‹ Главное меню", callback_data="back_main")],
                ])
            )
    except Exception as e:
        logging.error(f"check_pay handler error: {e}")
        await show_text(cb.message,
            "Не удалось проверить оплату. " + RETRY_ADVICE,
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                *pay_rows,
                [InlineKeyboardButton(text="🔄 Повторить", callback_data=f"check_pay:{order_id}")],
            ])
        )


@dp.callback_query(F.data.startswith("report_pay:"))
async def report_pay_handler(cb: CallbackQuery):
    """Клиент уверен что оплатил, но бот не нашёл - алертим админа с деталями заказа."""
    order_id = cb.data.split(":", 1)[1]
    uid = cb.from_user.id

    await cb.answer()

    try:
        db_order = await fk_get_order(order_id)
        user_info = await get_user(uid)
        username = (user_info.get("username") or "").strip() if user_info else ""
        full_name = (user_info.get("full_name") or "").strip() if user_info else ""
        # Имя клиента вставляется в HTML-сообщение. Без экранирования один
        # символ «<» в имени заставляет Telegram отклонить сообщение целиком,
        # и заказ до владельца просто не доходит. Внешний аудит 29.09.2026.
        user_label = await _who_user(uid)

        order_info = ""
        if db_order:
            order_info = (
                f"\n📦 Пакет: <b>{db_order.get('pack', '?')}</b>"
                f"\n💵 Сумма: <b>{db_order['amount_rub']}₽</b>"
                f"\n💎 Кредитов ожидается: <b>{db_order['credits']}</b>"
                f"\n⏰ Заказ создан: {db_order.get('created_at', '?')}"
                f"\n📊 Статус в БД: <b>{db_order['status']}</b>"
            )

        await bot.send_message(
            ADMIN_ID,
            f"🚨 <b>Заявка от клиента: «оплатил, но не пришло»</b>\n\n"
            f"👤 {user_label} ({await _who_user(uid)})\n"
            f"🆔 Заказ: <code>{order_id}</code>{order_info}\n\n"
            f"<b>Что делать:</b>\n"
            f"1. Проверить FreeKassa личный кабинет - есть ли платёж\n"
            f"2. Если есть - зачислить вручную через ⚖️ Управление балансами\n"
            f"3. Ответить клиенту в @{username or 'личке'}",
            parse_mode="HTML"
        )

        await cb.message.answer(
            "✅ <b>Заявка отправлена администратору.</b>\n\n"
            "Он проверит платёж в течение 30 минут и зачислит кредиты вручную.\n\n"
            "<i>Если очень срочно - напиши лично @neirosetkaalex с чеком об оплате 🙏</i>",
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [_eib("Главное меню", "back_main")],
            ])
        )
    except Exception as e:
        logging.error(f"report_pay error: {e}")
        await cb.message.answer(
            "Не удалось отправить заявку. " + RETRY_ADVICE, parse_mode="HTML",
        )


@dp.callback_query(F.data.startswith("paystars:"))
async def pay_stars(cb: CallbackQuery):
    """Старые кнопки Stars больше не выставляют счета."""
    await cb.answer("Оплата звёздами отключена. Открой магазин и выбери другой способ оплаты.",
                    show_alert=True)





# ── «🛒 Каталог» с нижней клавиатуры (23.11.2026) ────────────────────────
# Кнопка теперь обычная: отвечаем инлайн-кнопкой мини-приложения.
async def _send_catalog_button(message: Message, refresh_kb: bool = False):
    from aiogram.types import WebAppInfo
    from config import webapp_url
    if refresh_kb:
        try:
            from keyboards import kb_reply
            from config import is_admin
            await message.answer("🔄 Обновил кнопки внизу.",
                                 reply_markup=kb_reply(is_admin(message.from_user.id)))
        except Exception as e:
            logging.warning(f"catalog kb refresh: {e}")
    await message.answer(
        "🛒 <b>Каталог</b> — подписки на ИИ-сервисы, App Store и виртуальные номера.",
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(
            text="🛒 Открыть каталог", style="success",
            web_app=WebAppInfo(url=webapp_url("/webapp/shop")))]]))


@dp.message(F.text == "🛒 Каталог", StateFilter("*"))
async def reply_catalog(message: Message, state: FSMContext):
    await _send_catalog_button(message)


# Старая нижняя кнопка (web_app) у клиентов ещё висит. Каталог, открытый с неё,
# присылает сюда sendData — отвечаем рабочей кнопкой и меняем клавиатуру.
@dp.message(F.web_app_data)
async def webapp_data_catalog(message: Message, state: FSMContext):
    await _send_catalog_button(message, refresh_kb=True)
