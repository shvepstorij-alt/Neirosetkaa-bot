# -*- coding: utf-8 -*-
# Auto-split module "handlers_nsgifts" — part of Neirosetkaa-bot (refactored from bot.py).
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
    ReplyKeyboardMarkup, KeyboardButton
)
from aiogram.filters import ChatMemberUpdatedFilter, JOIN_TRANSITION, StateFilter
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup

from config import (
    ADMIN_ID, NSGIFTS_API_SECRET, NSGIFTS_LOGIN, NSGIFTS_PASSWORD, NSGIFTS_USER_ID,
    PERSONAL_USERNAME, WEBSHARE_PROXY, bot, dp, fk_pay_url, tg_name,
)
from runtime_state import (
    rt,
)
from states import (
    AdmNsgState,
)
from db import (
    fk_save_order, get_pool, set_setting, get_setting, get_coins, deduct_coins,
)
from keyboards import (
    _eib,
)
from common import (
    _who_user,
    _nsg_markup, _nsg_threshold, _nsg_usd_rate, check_not_blocked, fk_check_order_status, nsgifts_fulfill_after_payment,
    _fk_num_line, fk_card_line, admin_order_card_track,
)

@dp.message(F.text == "/nsg_dump")
async def cmd_nsg_dump(message: Message):
    """Диагностика структуры каталога NS Gifts — чтобы построить группировку по продуктам."""
    if message.from_user.id != ADMIN_ID:
        return
    import json as _json, html as _html
    if not rt.nsgifts_client:
        await message.answer("NS Gifts клиент не инициализирован.")
        return
    from ns_gifts import get_stock_cached
    stock = await get_stock_cached(rt.nsgifts_client)
    cats  = stock.get("categories", []) if isinstance(stock, dict) else []
    sample = cats[0] if cats else {}
    sample_svc = (sample.get("services") or [{}])[0] if isinstance(sample, dict) else {}
    report = {
        "top_keys": list(stock.keys()) if isinstance(stock, dict) else str(type(stock)),
        "num_categories": len(cats),
        "category_keys": list(sample.keys()),
        "service_keys": list(sample_svc.keys()),
        "sample_category": {k: v for k, v in sample.items() if k != "services"},
        "sample_service": sample_svc,
    }
    txt = _json.dumps(report, ensure_ascii=False, indent=1)[:3500]
    await message.answer(f"<pre>{_html.escape(txt)}</pre>", parse_mode="HTML")

    # Группировка по префиксу картинки: /static/images/categories/nintendo_eur.png → 'nintendo'
    import os as _os
    from collections import Counter as _Counter
    def _img_prefix(url, parts=1):
        base = _os.path.splitext((url or "").split("/")[-1])[0]  # nintendo_eur
        toks = base.split("_")
        return "_".join(toks[:parts]) if toks and toks[0] else "(нет)"
    for _p in (1, 2):
        cnt = _Counter(_img_prefix(c.get("image_url", ""), _p) for c in cats if isinstance(c, dict))
        lines = [f"{k} — {v}" for k, v in sorted(cnt.items(), key=lambda x: -x[1])]
        _chunk = "\n".join(lines)
        await message.answer(
            f"<b>Префикс картинки (первые {_p} токен(а)): {len(cnt)} групп</b>\n"
            f"<pre>{_html.escape(_chunk[:3500])}</pre>", parse_mode="HTML")


@dp.message(F.text.startswith("/nsg_markup_brand"))
async def cmd_nsg_markup_brand(message: Message):
    """Наценка по бренду для каталога NS Gifts (admin).
    /nsg_markup_brand — показать все переопределения
    /nsg_markup_brand <Бренд> <%> — задать
    /nsg_markup_brand <Бренд> - — убрать (вернуть общую)"""
    if message.from_user.id != ADMIN_ID:
        return
    _parts = (message.text or "").split()
    if len(_parts) < 3:
        # показать текущие переопределения + общую
        _glob = await _nsg_markup()
        pool = await get_pool()
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT key, value FROM settings WHERE key LIKE 'nsg_markup_brand:%' ORDER BY key")
        _lines = [f"• <b>{r['key'].split(':',1)[1]}</b> — {r['value']}%" for r in rows]
        await message.answer(
            f"📈 <b>Наценка NS Gifts по брендам</b>\n\n"
            f"Общая наценка: <b>{_glob:g}%</b>\n\n"
            + ("Переопределения:\n" + "\n".join(_lines) if _lines else "Переопределений нет.")
            + "\n\n<i>Задать:</i> <code>/nsg_markup_brand Battle.net 20</code>\n"
              "<i>Убрать:</i> <code>/nsg_markup_brand Battle.net -</code>",
            parse_mode="HTML")
        return
    _pct_raw = _parts[-1]
    _brand = " ".join(_parts[1:-1]).strip()
    if not _brand:
        await message.answer("Укажи бренд: <code>/nsg_markup_brand Battle.net 20</code>", parse_mode="HTML")
        return
    if _pct_raw == "-":
        pool = await get_pool()
        async with pool.acquire() as conn:
            await conn.execute("DELETE FROM settings WHERE key=$1", f"nsg_markup_brand:{_brand}")
        await message.answer(f"✅ Наценка для <b>{_brand}</b> сброшена на общую.", parse_mode="HTML")
        return
    try:
        _pct = float(_pct_raw.replace(",", "."))
    except Exception:
        await message.answer("Наценка должна быть числом: <code>/nsg_markup_brand Battle.net 20</code>", parse_mode="HTML")
        return
    await set_setting(f"nsg_markup_brand:{_brand}", str(_pct))
    await message.answer(f"✅ Наценка для <b>{_brand}</b>: <b>{_pct:g}%</b>", parse_mode="HTML")


async def _nsg_markup_for(brand: str) -> float:
    """Наценка % для бренда: настройка nsg_markup_brand:{brand} → иначе общая."""
    try:
        v = await get_setting(f"nsg_markup_brand:{brand}", "")
        if v not in (None, ""):
            return float(v)
    except Exception:
        pass
    return await _nsg_markup()


async def _nsg_markup_folder(folder: dict, brand: str) -> float:
    """Наценка: на конкретный товар (folder['markup']) → по бренду → общая."""
    if folder and folder.get("markup") is not None:
        try:
            return float(folder["markup"])
        except Exception:
            pass
    return await _nsg_markup_for(brand)


async def _nsg_prep():
    """Загружает админ-оверрайды каталога (скрытие/топ/наценка/переименование/слияние)
    из настроек и применяет к ns_gifts перед рендером."""
    import json as _j
    import ns_gifts as _ng
    def _p(v, d):
        try:
            return _j.loads(v) if v else d
        except Exception:
            return d
    _ng.set_overrides({
        "hidden":   _p(await get_setting("nsg_hidden", ""), []),
        "featured": _p(await get_setting("nsg_featured", ""), []),
        "markup":   _p(await get_setting("nsg_markup_map", ""), {}),
        "rename":   _p(await get_setting("nsg_rename_map", ""), {}),
        "merge":    _p(await get_setting("nsg_merge_map", ""), {}),
    })


# Сколько названий сервисов на странице (2 столбика × 10 = 20 на страницу).
_NSG_PAGE = 20


def _nsg_brand_parent_cb(stock, brand: str) -> str:
    """Куда вести «Назад» из экранов бренда — к списку его типа (первая страница)."""
    from ns_gifts import brand_bucket
    return f"nsg_type:{brand_bucket(stock, brand)}"


@dp.message(F.text.startswith("/nsg_proxy"), StateFilter("*"))
async def cmd_nsg_proxy(message: Message):
    """Проверяет ЛЮБОЙ прокси ДО того, как ставить его в Railway.

    /nsg_proxy http://логин:пароль@ip:порт — проверить новый;
    /nsg_proxy                              — проверить тот, что стоит сейчас.

    Смысл: без этой команды покупка нового прокси превращается в угадайку
    «поменял переменную → Redeploy → /nsg_check → опять не то». Здесь всё
    видно до изменения переменной. Проверяем ДВА адреса: нейтральный (жив ли
    прокси вообще и с каким IP нас видит мир) и сам api.ns.gifts (пускает ли
    он с этого адреса).
    """
    if message.from_user.id != ADMIN_ID:
        return
    import html as _h_pr, aiohttp as _ah_pr
    _parts = (message.text or "").split(maxsplit=1)
    _url = _parts[1].strip() if len(_parts) > 1 else (
        getattr(rt.nsgifts_client, "proxy", "") or "" if rt.nsgifts_client else "")
    if not _url:
        await message.answer(
            "Формат: <code>/nsg_proxy http://логин:пароль@ip:порт</code>\n\n"
            "Без аргумента проверяет тот прокси, что стоит сейчас.",
            parse_mode="HTML")
        return
    if not _url.startswith(("http://", "https://")):
        await message.answer("Нужна схема: строка должна начинаться с "
                             "<code>http://</code>", parse_mode="HTML")
        return
    # Пароль в ответ НЕ печатаем: сообщение может уйти дальше скриншотом.
    _safe = _url
    try:
        from urllib.parse import urlparse as _up_pr
        _u = _up_pr(_url)
        _safe = f"{_u.hostname}:{_u.port}" + (" (с логином)" if _u.username else " (без логина)")
    except Exception:
        _safe = "—"

    _wait = await message.answer(f"🛰 Проверяю прокси <code>{_h_pr.escape(_safe)}</code>…",
                                 parse_mode="HTML")
    _L = [f"🛰 <b>Проверка прокси</b>\n<code>{_h_pr.escape(_safe)}</code>\n"]
    _ip = ""
    try:
        async with _ah_pr.ClientSession() as _s_pr:
            async with _s_pr.get("https://api.ipify.org?format=json", proxy=_url,
                                 timeout=_ah_pr.ClientTimeout(total=15)) as _r_pr:
                _ip = str((await _r_pr.json()).get("ip", "?"))
        _L.append(f"✅ Прокси работает. Внешний IP: <code>{_h_pr.escape(_ip)}</code>")
    except Exception as _e_pr:
        _L.append(f"🚨 <b>Прокси не работает</b> — <code>{type(_e_pr).__name__}</code>")
        _L.append("<i>Нейтральный сайт через него не открылся. Такой прокси "
                  "ставить в Railway нельзя — каталог опять ляжет.</i>")
        await _wait.edit_text("\n".join(_L), parse_mode="HTML")
        return

    # Второй вопрос: пускает ли NS Gifts с этого адреса.
    try:
        async with _ah_pr.ClientSession() as _s2:
            async with _s2.get("https://api.ns.gifts/api/v2/stock", proxy=_url,
                               timeout=_ah_pr.ClientTimeout(total=15)) as _r2:
                _st2 = _r2.status
        if _st2 in (200, 401, 403):
            _L.append(f"✅ api.ns.gifts отвечает через этот прокси (HTTP {_st2}).")
            if _st2 == 403:
                _L.append(f"⚠️ <i>403 — сайт жив, но адрес <code>{_h_pr.escape(_ip)}</code> "
                          f"не в белом списке. Добавь его у NS Gifts.</i>")
        else:
            _L.append(f"⚠️ api.ns.gifts ответил HTTP {_st2}.")
    except Exception as _e2:
        _L.append(f"🚨 <b>api.ns.gifts через этот прокси не открывается</b> — "
                  f"<code>{type(_e2).__name__}</code>")
        _L.append("<i>Прокси живой, а до NS Gifts не достучаться: либо их сайт "
                  "лежит, либо этот прокси у них заблокирован.</i>")

    _L.append("\n<i>Если обе строки зелёные — можно ставить в NSGIFTS_PROXY "
              "и делать Redeploy.</i>")
    await _wait.edit_text("\n".join(_L), parse_mode="HTML",
                          disable_web_page_preview=True)


@dp.message(F.text.startswith("/nsg_check"), StateFilter("*"))
async def cmd_nsg_check(message: Message):
    """Что именно не так с NS Gifts — одной командой, без похода в логи.

    20.09.2026 клиенты не могли пополнить App Store, а в мини-аппе была одна
    красная строка «не удалось загрузить регионы». Причин у неё три, и
    различить их можно было только по логам Railway.

    СНАЧАЛА отвечаем, потом проверяем. Проверка нарочно делает СВЕЖИЙ запрос
    к поставщику, а он в том и состоянии, что не отвечает: логин ждёт до
    15 секунд и повторяется. Молчание всё это время читается как «команда не
    работает» — так и случилось при первом же запуске.
    """
    if message.from_user.id != ADMIN_ID:
        return
    import html as _h_nc
    _wait = await message.answer("🔎 Проверяю NS Gifts… до минуты, если поставщик молчит.")
    try:
        from ns_gifts import (get_stock_cached, get_apple_categories,
                              last_stock_error, invalidate_stock_cache)
        _L = ["🔎 <b>NS Gifts — проверка</b>\n"]
        if not rt.nsgifts_client:
            _L.append("🚨 <b>Клиент не инициализирован.</b>")
            _L.append("<i>При старте не хватило переменных: NSGIFTS_USER_ID, "
                      "NSGIFTS_LOGIN, NSGIFTS_API_SECRET. Проверь их в Railway "
                      "и сделай Redeploy.</i>")
            await _wait.edit_text("\n".join(_L), parse_mode="HTML")
            return
        _L.append("✅ Клиент инициализирован.")
        _px = getattr(rt.nsgifts_client, "proxy_host", "") or ""
        _L.append("🌐 Прокси: <code>" + _h_nc.escape(_px or "НЕ ЗАДАН") + "</code>"
                  + ("" if _px else
                     "\n<i>Без прокси Railway ходит с одного из трёх общих IP, "
                     "а у NS Gifts доступ по белому списку — логин будет "
                     "отклоняться с 403.</i>"))

        # ── Жив ли САМ прокси ───────────────────────────────────────────
        # Без этой проверки «TimeoutError» неразличим: то ли прокси принимает
        # соединение и не пересылает, то ли молчит api.ns.gifts. Стучимся
        # через тот же прокси на нейтральный сайт — он отвечает всегда.
        # Заодно видно наш внешний IP: именно он должен стоять в белом
        # списке NS Gifts, и по нему сразу понятно, тот ли адрес.
        if _px:
            try:
                import aiohttp as _ah_nc
                async with _ah_nc.ClientSession() as _s_nc:
                    async with _s_nc.get(
                            "https://api.ipify.org?format=json",
                            proxy=rt.nsgifts_client.proxy,
                            timeout=_ah_nc.ClientTimeout(total=12)) as _r_nc:
                        _ip_nc = (await _r_nc.json()).get("ip", "?")
                _L.append(f"🛰 Прокси живой. Наш внешний IP: <code>{_h_nc.escape(str(_ip_nc))}</code>")
                _L.append("<i>Этот адрес и должен быть в белом списке NS Gifts.</i>")
            except Exception as _e_px:
                _L.append(f"🛰 <b>Через прокси не открылся даже нейтральный сайт</b> "
                          f"(<code>{type(_e_px).__name__}</code>).")
                _L.append("➡️ <b>Значит дело в ПРОКСИ, а не в NS Gifts.</b> "
                          "Меняй NSGIFTS_PROXY и делай Redeploy.")

        # Свежий запрос, а не кэш: смысл проверки в том, отвечает ли поставщик СЕЙЧАС.
        invalidate_stock_cache()
        _stock = await get_stock_cached(rt.nsgifts_client)
        _err, _ago = last_stock_error()
        if not _stock:
            _L.append("\n🚨 <b>Каталог не загрузился.</b>")
            _L.append(f"<i>Ответ поставщика:</i> <code>{_h_nc.escape(_err or '—')}</code>")
            _lw = (_err or "").lower()
            if "proxy" in _lw:
                _L.append("\n➡️ <b>Не отвечает ПРОКСИ.</b> Меняй NSGIFTS_PROXY "
                          "в Railway и делай Redeploy.")
            elif "timeout" in _lw:
                _L.append("\n➡️ <b>Не отвечает сам api.ns.gifts</b> (или прокси "
                          "молча глотает запрос). Если прокси задан — проверь "
                          "его отдельно; если нет — это на стороне NS Gifts.")
            elif "403" in _lw:
                _L.append("\n➡️ <b>Доступ отклонён.</b> Либо креды, либо IP не "
                          "в белом списке NS Gifts.")
            else:
                _L.append("\n➡️ Причина выше — с ней и идти в поддержку NS Gifts.")
        else:
            _cats = _stock.get("categories", []) or []
            _apple = get_apple_categories(_stock) or []
            _L.append(f"\n✅ Каталог получен: категорий <b>{len(_cats)}</b>, "
                      f"Apple-регионов в наличии <b>{len(_apple)}</b>.")
            if not _apple:
                _L.append("⚠️ <i>Apple-карт в наличии НЕТ — пополнение App Store "
                          "клиентам сейчас недоступно, и это не поломка.</i>")
            else:
                _L.append("<i>" + _h_nc.escape(", ".join(
                    str(c.get("category_name", "?")) for c in _apple[:8])) + "</i>")
            if _err:
                _L.append(f"\n<i>Последний сбой был {_ago // 60} мин назад: "
                          f"<code>{_h_nc.escape(_err)}</code></i>")

        try:
            _bal = await rt.nsgifts_client.check_balance()
            _L.append(f"\n💰 Баланс: <code>{_h_nc.escape(str(_bal))[:200]}</code>")
        except Exception as _e_b:
            _L.append(f"\n⚠️ Баланс не проверить: <code>"
                      f"{_h_nc.escape(str(_e_b)[:150]) or type(_e_b).__name__}</code>")

        await _wait.edit_text("\n".join(_L), parse_mode="HTML",
                              disable_web_page_preview=True)
    except Exception as _e_nc:
        # Молчащая команда — худший исход: непонятно, сломана она или думает.
        logging.error(f"/nsg_check: {_e_nc}", exc_info=True)
        try:
            await _wait.edit_text(
                "⚠️ <b>Проверка упала</b>\n<code>"
                + _h_nc.escape(f"{type(_e_nc).__name__}: {str(_e_nc)[:250]}")
                + "</code>", parse_mode="HTML")
        except Exception:
            pass


@dp.callback_query(F.data == "nsg_shop")
async def nsg_shop(cb: CallbackQuery):
    """Каталог «Гифт-карты и игры» — выбор типа (первый уровень)."""
    await cb.answer()
    await _nsg_prep()
    from ns_gifts import get_stock_cached, get_buckets_present, get_all_brands
    from common import nsg_catalog_problem
    stock = await get_stock_cached(rt.nsgifts_client) if rt.nsgifts_client else {}
    # need_apple=False: здесь общий каталог, а не только Apple-регионы.
    _code, _msg = await nsg_catalog_problem(stock, need_apple=False)
    if _code:
        await cb.message.answer("⚠️ " + _msg)
        return
    buckets = get_buckets_present(stock)
    if not buckets:
        await cb.message.answer(
            "⚠️ Каталог сейчас пуст — у поставщика нет товара в наличии. "
            "Загляни через час или напиши @neirosetkaalex.")
        return
    total = len(get_all_brands(stock))
    rows = [[InlineKeyboardButton(text=f"{title} · {n}", callback_data=f"nsg_type:{key}")]
            for key, title, n in buckets]
    rows.append([InlineKeyboardButton(text="⬅️ В магазин", callback_data="menu_shop")])
    text = (
        "🎁 <b>Гифт-карты и игры</b>\n\n"
        f"В каталоге <b>{total}</b> сервисов и игр. Код приходит <b>автоматически</b> "
        "сразу после оплаты.\n\n"
        "<b>Выбери раздел:</b>"
    )
    try:
        await cb.message.edit_text(text, reply_markup=InlineKeyboardMarkup(inline_keyboard=rows), parse_mode="HTML")
    except Exception:
        await cb.message.answer(text, reply_markup=InlineKeyboardMarkup(inline_keyboard=rows), parse_mode="HTML")


async def _render_type_page(cb: CallbackQuery, bucket: str, page: int):
    """Рендер страницы списка сервисов типа (конкретные названия, постранично)."""
    await cb.answer()
    if not rt.nsgifts_client:
        await cb.message.answer("⚠️ Сервис временно недоступен.")
        return
    await _nsg_prep()
    from ns_gifts import get_stock_cached, get_brands_by_bucket, BUCKET_TITLES
    stock  = await get_stock_cached(rt.nsgifts_client)
    brands = get_brands_by_bucket(stock, bucket)
    if not brands:
        await cb.message.answer("⚠️ Раздел пуст. Открой каталог заново.")
        return
    pages = max(1, (len(brands) + _NSG_PAGE - 1) // _NSG_PAGE)
    page  = max(0, min(page, pages - 1))
    chunk = brands[page * _NSG_PAGE:(page + 1) * _NSG_PAGE]
    rows = []
    _row = []
    for b in chunk:
        _c = f" · {b['cats']}" if b["cats"] > 1 else ""
        _fire = "🔥 " if b.get("featured") else ""
        _row.append(InlineKeyboardButton(text=f"{_fire}{b['brand']}{_c}",
                                         callback_data=f"nsgb:{b['token']}"))
        if len(_row) == 2:            # 2 столбика
            rows.append(_row); _row = []
    if _row:
        rows.append(_row)
    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton(text="‹ Назад", style="primary",
                                        callback_data=f"nsgp:{bucket}:{page-1}"))
    if page < pages - 1:
        nav.append(InlineKeyboardButton(text="Далее ›", style="success",
                                        callback_data=f"nsgp:{bucket}:{page+1}"))
    if nav:
        rows.append(nav)
    rows.append([InlineKeyboardButton(text="⬅️ К разделам", callback_data="nsg_shop")])
    title = BUCKET_TITLES.get(bucket, "Каталог")
    _pg = f"  (стр. {page+1}/{pages})" if pages > 1 else ""
    text = f"<b>{title}</b> · {len(brands)}{_pg}\n\nВыбери сервис 👇"
    try:
        await cb.message.edit_text(text, reply_markup=InlineKeyboardMarkup(inline_keyboard=rows), parse_mode="HTML")
    except Exception:
        await cb.message.answer(text, reply_markup=InlineKeyboardMarkup(inline_keyboard=rows), parse_mode="HTML")


@dp.callback_query(F.data.startswith("nsg_type:"))
async def nsg_type(cb: CallbackQuery):
    """Список сервисов типа — сразу названиями, постранично (без поиска по буквам)."""
    bucket = cb.data.split(":", 1)[1]
    await _render_type_page(cb, bucket, 0)


@dp.callback_query(F.data.startswith("nsgp:"))
async def nsg_page(cb: CallbackQuery):
    """Страница списка сервисов выбранного типа."""
    _p = cb.data.split(":")
    bucket = _p[1] if len(_p) > 2 else ""
    try:
        page = int(_p[-1])
    except Exception:
        page = 0
    await _render_type_page(cb, bucket, page)


@dp.callback_query(F.data.startswith("nsgb:"))
async def nsg_brand(cb: CallbackQuery):
    """Категории выбранного бренда (четвёртый уровень)."""
    if not rt.nsgifts_client:
        await cb.answer()
        await cb.message.answer("⚠️ Сервис временно недоступен.")
        return
    token = cb.data.split(":", 1)[1]
    await _nsg_prep()
    from ns_gifts import get_stock_cached, get_folder_by_token, region_flag, variant_label
    stock  = await get_stock_cached(rt.nsgifts_client)
    folder = get_folder_by_token(stock, token)
    if not folder:
        await cb.answer()
        await cb.message.answer("⚠️ Сервис не найден. Открой каталог заново.")
        return
    brand = folder["brand"]
    cats  = folder["_cat_objs"]
    if not cats:
        await cb.answer()
        await cb.message.answer("⚠️ Товары этого сервиса закончились. Попробуй позже.")
        return
    # Если у папки одна категория — сразу к номиналам (cb.answer() сделает nsg_cat).
    if len(cats) == 1:
        return await nsg_cat(cb, cat_id=cats[0]["category_id"])
    await cb.answer()
    rows = []
    for c in cats:
        cname = c.get("category_name", "")
        rows.append([InlineKeyboardButton(
            text=f"{region_flag(cname)} {variant_label(brand, cname)}",
            callback_data=f"nsg_cat:{c['category_id']}")])
    rows.append([InlineKeyboardButton(text="⬅️ Назад", callback_data=f"nsg_type:{folder['bucket']}")])
    text = f"🎁 <b>{brand}</b>\n\nВыбери вариант 👇"
    try:
        await cb.message.edit_text(text, reply_markup=InlineKeyboardMarkup(inline_keyboard=rows), parse_mode="HTML")
    except Exception:
        await cb.message.answer(text, reply_markup=InlineKeyboardMarkup(inline_keyboard=rows), parse_mode="HTML")


@dp.callback_query(F.data == "nsg_start")
async def nsg_start(cb: CallbackQuery):
    """Экран выбора региона App Store / iCloud."""
    await cb.answer()
    if not rt.nsgifts_client:
        await cb.message.answer("⚠️ Сервис временно недоступен. Напиши @neirosetkaalex")
        return

    from ns_gifts import get_stock_cached, get_apple_categories, region_flag
    stock = await get_stock_cached(rt.nsgifts_client)
    cats  = get_apple_categories(stock)

    if not cats:
        await cb.message.answer("⚠️ Каталог Apple Gift Card временно пуст. Попробуй позже.")
        return

    rows = []
    for cat in cats:
        flag  = region_flag(cat["category_name"])
        # Очищаем название: "Apple Gift Card Russia" → "Russia"
        short = cat["category_name"]
        for strip in ("Apple Gift Card", "App Store", "iTunes", "Gift Card"):
            short = short.replace(strip, "").strip()
        rows.append([InlineKeyboardButton(
            text=f"{flag} {short}",
            callback_data=f"nsg_cat:{cat['category_id']}"
        )])

    rows.append([InlineKeyboardButton(text="🌍 Как сменить регион Apple ID", callback_data="nsg_region_help")])
    rows.append([InlineKeyboardButton(text="⬅️ В магазин", callback_data="menu_shop")])
    kb = InlineKeyboardMarkup(inline_keyboard=rows)

    text = (
        "🍎 <b>App Store / iCloud — пополнение Apple ID</b>\n\n"
        "Код придёт <b>автоматически сразу</b> после оплаты.\n"
        "Подходит для App Store, iCloud+, Apple Music, Apple TV+.\n\n"
        "<b>Выбери регион пополнения:</b>"
    )
    try:
        await cb.message.edit_text(text, reply_markup=kb, parse_mode="HTML")
    except Exception:
        await cb.message.answer(text, reply_markup=kb, parse_mode="HTML")


@dp.callback_query(F.data.startswith("nsg_cat:"))
async def nsg_cat(cb: CallbackQuery, cat_id: int = None):
    """Экран выбора суммы пополнения. cat_id можно передать явно (форвард из nsgb)."""
    await cb.answer()
    if not rt.nsgifts_client:
        await cb.message.answer("⚠️ Сервис временно недоступен.")
        return

    if cat_id is None:
        cat_id = int(cb.data.split(":")[1])

    await _nsg_prep()
    from ns_gifts import (get_stock_cached, find_category, region_flag,
                          calc_price_rub, brand_of, is_apple_brand, get_folder_by_category)
    stock  = await get_stock_cached(rt.nsgifts_client)
    cat    = find_category(stock, cat_id)

    if not cat:
        await cb.message.answer("⚠️ Категория не найдена. Попробуй снова.")
        return

    folder = get_folder_by_category(stock, cat_id)
    brand  = folder["brand"] if folder else brand_of(cat.get("category_name", ""))
    apple  = is_apple_brand(brand)
    usd_rate   = await _nsg_usd_rate()
    markup_pct = await _nsg_markup_folder(folder, brand)

    # Фильтруем только товары в наличии, сортируем по цене
    services = sorted(
        [s for s in cat.get("services", []) if s.get("in_stock", 0) > 0],
        key=lambda s: s["price"]
    )

    if not services:
        await cb.message.answer("⚠️ Товары в этой категории закончились. Попробуй позже.")
        return

    flag = region_flag(cat["category_name"])
    rows = []
    for svc in services:
        price_rub = calc_price_rub(svc["price"], usd_rate, markup_pct)
        # Номинал из названия: "Battle.net | US | 10 USD" → "10 USD"
        parts    = svc["service_name"].split("|")
        nominal  = parts[-1].strip() if parts else svc["service_name"]
        rows.append([InlineKeyboardButton(
            text=f"{nominal}  —  {price_rub:,} ₽".replace(",", " "),
            callback_data=f"nsg_svc:{svc['service_id']}:{cat_id}"
        )])

    if apple:
        short = cat["category_name"]
        for strip in ("Apple Gift Card", "App Store", "iTunes", "Gift Card"):
            short = short.replace(strip, "").strip()
        text = (
            f"🍎 <b>App Store / iCloud — {flag} {short}</b>\n\n"
            f"Выбери сумму пополнения 👇\n\n"
            f"<i>Код придёт сразу после оплаты</i>"
        )
        rows.append([InlineKeyboardButton(text="⬅️ Назад", callback_data="nsg_start")])
    else:
        from ns_gifts import variant_label
        _var = variant_label(brand, cat["category_name"])
        _hdr = f"🎁 <b>{brand}</b>" + (f" — {flag} {_var}" if _var and _var != "Оригинал" else "")
        text = f"{_hdr}\n\nВыбери номинал 👇\n\n<i>Код придёт сразу после оплаты</i>"
        # Папка с одной категорией: nsgb форвардит сюда → «Назад» ведём на список типа,
        # чтобы не зациклиться. Иначе — к вариантам папки.
        _single = bool(folder) and len(folder["_cat_objs"]) <= 1
        _back = f"nsg_type:{folder['bucket']}" if (_single and folder) else \
                (f"nsgb:{folder['token']}" if folder else "nsg_shop")
        rows.append([InlineKeyboardButton(text="⬅️ Назад", callback_data=_back)])

    kb = InlineKeyboardMarkup(inline_keyboard=rows)
    try:
        await cb.message.edit_text(text, reply_markup=kb, parse_mode="HTML")
    except Exception:
        await cb.message.answer(text, reply_markup=kb, parse_mode="HTML")


@dp.callback_query(F.data.startswith("nsg_svc:"))
async def nsg_svc(cb: CallbackQuery, state: FSMContext = None):
    """Экран подтверждения — показывает цену и кнопку оплаты."""
    try:
        await cb.answer()
    except Exception:
        pass
    if not rt.nsgifts_client:
        await cb.message.answer("⚠️ Сервис временно недоступен.")
        return

    parts      = cb.data.split(":")
    service_id = int(parts[1])
    cat_id     = int(parts[2])
    uid        = cb.from_user.id

    if not await check_not_blocked(cb, uid):
        return

    await _nsg_prep()
    from ns_gifts import (get_stock_cached, find_category, calc_price_rub,
                          brand_of, is_apple_brand, get_folder_by_category)
    stock      = await get_stock_cached(rt.nsgifts_client)
    cat        = find_category(stock, cat_id)
    service    = None
    if cat:
        service = next((s for s in cat.get("services", [])
                        if s["service_id"] == service_id), None)

    if not service:
        await cb.message.answer("⚠️ Товар не найден. Попробуй выбрать снова.")
        return

    # Наличие проверяем ПЕРЕД созданием заказа: карточка могла быть открыта
    # давно (каталог кэшируется до 30 минут), и товар мог закончиться —
    # раньше клиент успевал оплатить то, что уже нельзя выдать.
    if int(service.get("in_stock", 0) or 0) <= 0:
        await cb.message.answer(
            "😔 Этот номинал только что закончился.\n\n"
            "Обнови каталог и выбери другой — или напиши @" + PERSONAL_USERNAME + ".",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="🔄 Обновить список", callback_data=f"nsg_cat:{cat_id}")],
                [_eib("Главное меню", "back_main")],
            ]))
        return

    folder     = get_folder_by_category(stock, cat_id)
    brand      = folder["brand"] if folder else brand_of(cat.get("category_name", ""))
    apple      = is_apple_brand(brand)
    usd_rate   = await _nsg_usd_rate()
    markup_pct = await _nsg_markup_folder(folder, brand)
    price_rub  = calc_price_rub(service["price"], usd_rate, markup_pct)

    # ── Промокод (02.12.2026): тот же, что в мини-приложении ──
    # Скидка не опускает цену ниже закупки + комиссии платёжки.
    full_price = price_rub
    promo_code, promo_line = None, ""
    _pd = {}
    try:
        _pd = (await state.get_data()) if state else {}
    except Exception:
        _pd = {}
    if _pd.get("nsg_promo"):
        from common import _appstore_promo_pct, _appstore_apply_promo, _appstore_fee_pct
        _pct, _perr = await _appstore_promo_pct(_pd["nsg_promo"], uid)
        if _pct:
            _np = _appstore_apply_promo(price_rub, _pct, service["price"], usd_rate,
                                        await _appstore_fee_pct())
            if _np < price_rub:
                _real = round((1 - _np / price_rub) * 100)
                promo_code = _pd["nsg_promo"]
                price_rub = _np
                promo_line = (f"🎟 Промокод <b>{promo_code}</b>: −{_real}%"
                              + (f" <i>(до {_pct}%, но не ниже закупочной цены)</i>" if _real < _pct else "")
                              + "\n")
            else:
                promo_line = (f"🎟 Промокод <b>{_pd['nsg_promo']}</b> на этот номинал не даёт скидки: "
                              f"цена уже равна закупочной.\n")
        else:
            promo_line = f"🎟 Промокод не применён: {_perr}\n"
            try:
                await state.update_data(nsg_promo=None)
            except Exception:
                pass

    # Формируем order_id для FreeKassa
    import time as _t
    order_id = f"nsg_{service_id}_{uid}_{int(_t.time())}"

    # Сохраняем в nsgifts_orders (status=pending, ждём оплаты)
    pool = await get_pool()
    async with pool.acquire() as conn:
        await conn.execute("""
            INSERT INTO nsgifts_orders
                (user_id, fk_order_id, service_id, service_name,
                 quantity, price_usd, price_rub, status)
            VALUES ($1,$2,$3,$4,1,$5,$6,'pending')
            ON CONFLICT (fk_order_id) DO NOTHING
        """, uid, order_id, service_id,
             service.get("service_name", ""), service["price"], price_rub)

    # Сохраняем в fk_orders (credits=0 — не начисляем кредиты)
    await fk_save_order(order_id, uid, 0, price_rub, pack=f"nsg:{service_id}", promo_code=promo_code)

    # Ссылка на оплату FreeKassa
    pay_url = fk_pay_url(price_rub, order_id)

    parts_name = service.get("service_name", "").split("|")
    nominal    = parts_name[-1].strip() if parts_name else service.get("service_name", "")

    # Монетки (бонусный баланс) — можно применить к любой оплате
    user_coins = await get_coins(uid)
    coins_used = int(min(user_coins, price_rub)) if user_coins >= 1 else 0
    rest = max(0, price_rub - coins_used)

    coins_line = ""
    if coins_used > 0:
        coins_line = f"🪙 Монетки: <b>−{coins_used} ₽</b> (баланс {int(user_coins)} ₽)\n"

    _hdr_svc = "🍎 <b>App Store / iCloud</b>" if apple else f"🎁 <b>{brand}</b>"
    text = (
        f"{_hdr_svc}\n\n"
        f"📦 <b>{service.get('service_name', nominal)}</b>\n" +
        (f"💵 Цена: <s>{full_price:,} ₽</s> <b>{price_rub:,} ₽</b>\n" if price_rub < full_price
         else f"💵 Цена: <b>{price_rub:,} ₽</b>\n").replace(",", " ") +
        promo_line + coins_line + "\n" +
        f"После оплаты код придёт <b>автоматически</b> в этот чат.\n"
        f"🆔 Заказ: <code>{order_id}</code>"
    )

    rows = []
    if coins_used > 0 and rest == 0:
        rows.append([InlineKeyboardButton(
            text=f"🪙 Оплатить монетками ({coins_used} ₽)",
            callback_data=f"nsg_full_coins:{order_id}")])
    elif coins_used > 0:
        rows.append([InlineKeyboardButton(
            text=f"🪙 {coins_used} ₽ монетками + СБП {rest:,} ₽".replace(",", " "),
            callback_data=f"nsg_coins_sbp:{order_id}")])
        rows.append([InlineKeyboardButton(
            text=f"💳 Оплатить всё СБП ({price_rub:,} ₽)".replace(",", " "),
            url=pay_url)])
    else:
        rows.append([InlineKeyboardButton(
            text=f"💳 Оплатить {price_rub:,} ₽".replace(",", " "),
            url=pay_url)])
    if promo_code:
        rows.append([InlineKeyboardButton(text=f"❌ Убрать промокод ({promo_code})",
                                          callback_data=f"nsg_promo_off:{service_id}:{cat_id}")])
    else:
        rows.append([InlineKeyboardButton(text="🎟 Применить промокод",
                                          callback_data=f"nsg_promo:{service_id}:{cat_id}")])
    rows.append([InlineKeyboardButton(text="🔄 Проверить оплату", callback_data=f"nsg_check:{order_id}")])
    rows.append([InlineKeyboardButton(text="⬅️ Назад", callback_data=f"nsg_cat:{cat_id}")])
    kb = InlineKeyboardMarkup(inline_keyboard=rows)
    try:
        await cb.message.edit_text(text, reply_markup=kb, parse_mode="HTML")
    except Exception:
        await cb.message.answer(text, reply_markup=kb, parse_mode="HTML")


@dp.callback_query(F.data.startswith("nsg_check:"))
async def nsg_check_payment(cb: CallbackQuery):
    """Ручная проверка оплаты по кнопке (если FK webhook задержался)."""
    await cb.answer("Проверяем оплату…", show_alert=False)
    order_id = cb.data.split(":", 1)[1]
    uid      = cb.from_user.id

    fk_status = await fk_check_order_status(order_id)
    if fk_status and fk_status.get("status") == "paid":
        # Оплачен — выполняем заказ
        pool = await get_pool()
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT * FROM nsgifts_orders WHERE fk_order_id=$1", order_id
            )
        # Заказ должен принадлежать нажавшему — иначе код уйдёт не тому клиенту
        if row and int(row["user_id"]) != int(uid):
            await cb.answer("Этот заказ принадлежит другому аккаунту.", show_alert=True)
            return
        # Раньше ЛЮБОЙ статус кроме pending отвечал «заказ уже выполнен» —
        # и клиент со сгоревшей выдачей (status='failed', кодов нет) получал
        # бодрое «код должен быть выше в чате» и ждал впустую.
        # Внешний аудит 29.09.2026, пункт №25.
        _st = (row["status"] if row else "") or ""
        _has_pins = bool(row and (row["pins_json"] or "").strip()) if row else False
        if not row:
            await cb.message.answer(
                "⚠️ Оплата найдена, но заказ в базе не найден.\n"
                f"Напиши @{PERSONAL_USERNAME} — разберёмся вручную.")
            try:
                await bot.send_message(
                    ADMIN_ID,
                    f"🚨 <b>App Store: оплата есть, заказа нет</b>\n"
                    + await _fk_num_line(order_id) +
                    f"🆔 <code>{order_id}</code>\n👤 {await _who_user(uid)}",
                    parse_mode="HTML")
            except Exception:
                pass
        elif _st in ("pending", "paying"):
            # ПЕРЕД закупкой смотрим ФИНАНСОВЫЙ статус заказа, а не только
            # статус выдачи. Возврат монеток закрывает fk_orders (refunded),
            # но nsgifts_orders остаётся в pending/paying. Если клиент после
            # этого оплатит старую ссылку на уменьшенную доплату и нажмёт
            # «Проверить оплату», бот покупал ПОЛНЫЙ товар по заказу, деньги
            # за который уже вернули. Повторный внешний аудит 30.09.2026, №4.
            _fk_st = "__error__"
            try:
                async with pool.acquire() as _c_fs:
                    _fk_st = (await _c_fs.fetchval(
                        "SELECT COALESCE(status,'') FROM fk_orders WHERE order_id=$1",
                        order_id) or "")
            except Exception as _e_fs:
                logging.error(f"nsg_check: не прочитал статус заказа {order_id}: {_e_fs}")
            if _fk_st in ("refunded", "cancelled", "__error__"):
                await cb.message.answer(
                    "⚠️ Оплата найдена, но заказ уже закрыт — деньги по нему "
                    "возвращались.\n\nСам ничего не выдаю: написал "
                    f"@{PERSONAL_USERNAME}, он разберётся и выдаст вручную.")
                try:
                    await bot.send_message(
                        ADMIN_ID,
                        f"🚨 <b>App Store: оплата по ЗАКРЫТОМУ заказу</b>\n\n"
                        f"👤 {await _who_user(uid)}\n"
                        f"📦 {tg_name(row['service_name'])}\n"
                        + await _fk_num_line(order_id) +
                        f"🆔 <code>{order_id}</code>\n"
                        f"Статус заказа: <code>{_fk_st}</code>\n\n"
                        f"Клиент оплатил старую ссылку уже после возврата "
                        f"монеток. Ничего не докупаю — реши вручную.",
                        parse_mode="HTML")
                except Exception:
                    pass
                return
            # Внутри fulfill стоит атомарный захват — параллельный вебхук
            # не сможет купить второй код.
            await nsgifts_fulfill_after_payment(order_id, uid)
        elif _st == "processing":
            # Если выдача идёт прямо сейчас — просто просим подождать. Если
            # заказ висит давно (бота перезапустили посреди выдачи), пробуем
            # разобрать: спросим поставщика про уже созданный заказ. Ничего
            # не докупаем — только забираем то, что уже куплено.
            _age = 0.0
            try:
                async with pool.acquire() as _c_age:
                    _age = float(await _c_age.fetchval(
                        "SELECT EXTRACT(EPOCH FROM (NOW() - created_at)) "
                        "FROM nsgifts_orders WHERE fk_order_id=$1", order_id) or 0)
            except Exception:
                _age = 0.0
            if _age > 300:
                await cb.message.answer("⏳ Проверяю заказ у поставщика — минутку…")
                from common import nsgifts_recover_stuck
                _res = await nsgifts_recover_stuck(order_id)
                if _res not in ("delivered_local", "delivered_remote"):
                    await cb.message.answer(
                        "😔 Код пока не готов. Уже разбираюсь вручную — "
                        f"напиши @{PERSONAL_USERNAME}, если не придёт в течение 15 минут.")
            else:
                await cb.message.answer(
                    "⏳ Код уже получаем — это занимает несколько секунд.\n"
                    "Он придёт сюда же сообщением. Если через 5 минут не пришёл — "
                    f"напиши @{PERSONAL_USERNAME}.")
        elif _st == "fulfilled" and _has_pins and row["delivered_at"] is None:
            # Код куплен и сохранён, но клиенту он не уходил: процесс убили
            # между сохранением и отправкой. Раньше тут отвечали «код выше в
            # чате» — клиент искал несуществующее сообщение.
            # Это переотправка СВОЕГО кода, а не покупка нового.
            await cb.message.answer("⏳ Секунду, досылаю код…")
            from common import nsgifts_recover_stuck
            await nsgifts_recover_stuck(order_id)
        elif _st == "fulfilled" and _has_pins:
            await cb.message.answer("✅ Заказ выполнен — код выше в этом чате.")
        else:
            # failed, либо fulfilled без кодов — выдачи по факту не было.
            await cb.message.answer(
                "😔 Оплата прошла, но код автоматически не выдался.\n\n"
                f"Напиши @{PERSONAL_USERNAME} — пришлю вручную в течение 15 минут! 🙏")
            try:
                await bot.send_message(
                    ADMIN_ID,
                    f"🚨 <b>App Store: клиент жмёт «проверить оплату», а выдачи нет</b>\n"
                    + await _fk_num_line(order_id) +
                    f"🆔 <code>{order_id}</code>\n"
                    f"👤 {await _who_user(uid)}\n"
                    f"Статус заказа: <code>{_st or '—'}</code>",
                    parse_mode="HTML")
            except Exception:
                pass
    else:
        await cb.answer(
            "Оплата пока не найдена. Если оплатил — подожди 1–2 минуты и попробуй снова.",
            show_alert=True
        )


# ──────────────────────────────────────────────────────────────────────────────
#  Выполнение заказа через NS Gifts API (вызывается после подтверждения оплаты)
# ──────────────────────────────────────────────────────────────────────────────

@dp.callback_query(F.data.startswith("nsg_full_coins:"))
async def nsg_full_coins(cb: CallbackQuery):
    """Оплата App Store-заказа полностью монетками."""
    await cb.answer()
    order_id = cb.data.split(":", 1)[1]
    uid = cb.from_user.id
    pool = await get_pool()
    # Атомарно захватываем заказ (защита от двойного клика → двойного списания/закупки)
    async with pool.acquire() as conn:
        _claim = await conn.execute(
            "UPDATE nsgifts_orders SET status='paying' "
            "WHERE fk_order_id=$1 AND user_id=$2 AND status='pending'", order_id, uid)
        row = await conn.fetchrow(
            "SELECT * FROM nsgifts_orders WHERE fk_order_id=$1 AND user_id=$2", order_id, uid)
    if not row or _claim.split()[-1] == "0":
        await cb.answer("Заказ не найден или уже оплачен.", show_alert=True)
        return
    required = int(row["price_rub"])
    async def _rollback():
        try:
            async with pool.acquire() as _c:
                await _c.execute("UPDATE nsgifts_orders SET status='pending' WHERE fk_order_id=$1 AND status='paying'", order_id)
        except Exception:
            pass
    if await get_coins(uid) < required:
        await _rollback()
        await cb.answer("Недостаточно монеток.", show_alert=True)
        return
    # Заказ ОПЛАЧЕН — монетками. Раньше статус оставался 'pending', и через
    # сутки фоновый возврат отдавал монетки обратно, хотя код уже выдан:
    # клиент оставался и с кодом, и с деньгами. Нашёл внешний аудит
    # 29.09.2026. Возврат при СБОЕ выдачи никуда не делся — он теперь
    # привязан к статусу самой выдачи (см. coins_refund_loop).
    # Списание и отметка оплаты — ОДНОЙ транзакцией: сбой между ними уносил
    # монетки, а заказ оставался неоплаченным. Повторный аудит, пункт №10.
    try:
        async with pool.acquire() as _c_cs:
            async with _c_cs.transaction():
                if not await deduct_coins(uid, required, conn=_c_cs):
                    raise _NoCoins()
                await _c_cs.execute(
                    "UPDATE fk_orders SET coins_spent=$1, status='paid', paid_at=NOW() "
                    "WHERE order_id=$2", required, order_id)
                # Вебхука не будет — промокод отмечаем сами (02.12.2026).
                _pc_fc = await _c_cs.fetchval(
                    "SELECT promo_code FROM fk_orders WHERE order_id=$1", order_id)
                if _pc_fc:
                    from db import mark_promo_used as _mpu
                    await _mpu(_pc_fc, uid, _c_cs)
    except _NoCoins:
        await _rollback()
        await cb.answer("Недостаточно монеток.", show_alert=True)
        return
    except Exception as _e_cs:
        logging.error(f"nsg_full_coins оплата {order_id}: {_e_cs}")
        await _rollback()
        await cb.answer("Не получилось провести оплату. Попробуй ещё раз.",
                        show_alert=True)
        return
    new_coins = await get_coins(uid)
    try:
        await cb.message.edit_text(
            f"🪙 <b>Оплачено монетками!</b>\n\n"
            f"📦 <b>{row['service_name']}</b>\n"
            f"🪙 Списано: <b>{required} ₽</b>\n"
            f"🪙 Остаток монеток: <b>{new_coins:.0f} ₽</b>\n\n"
            f"Получаем код — займёт пару секунд… ⏳",
            parse_mode="HTML")
    except Exception:
        pass
    try:
        await bot.send_message(
            ADMIN_ID,
            f"🪙 <b>App Store: оплачено монетками</b>\n"
            f"👤 {await _who_user(uid)}\n📦 {row['service_name']}\n"
            f"🪙 {required} ₽  💳 СБП 0 ₽\n🆔 <code>{order_id}</code>",
            parse_mode="HTML")
    except Exception:
        pass
    await nsgifts_fulfill_after_payment(order_id, uid)


@dp.callback_query(F.data.startswith("nsg_coins_sbp:"))
async def nsg_coins_sbp(cb: CallbackQuery):
    """Частичная оплата App Store-заказа: монетки + остаток СБП."""
    await cb.answer()
    order_id = cb.data.split(":", 1)[1]
    uid = cb.from_user.id
    pool = await get_pool()
    # Атомарно захватываем заказ (защита от двойного клика)
    async with pool.acquire() as conn:
        _claim = await conn.execute(
            "UPDATE nsgifts_orders SET status='paying' "
            "WHERE fk_order_id=$1 AND user_id=$2 AND status='pending'", order_id, uid)
        row = await conn.fetchrow(
            "SELECT * FROM nsgifts_orders WHERE fk_order_id=$1 AND user_id=$2", order_id, uid)
    if not row or _claim.split()[-1] == "0":
        await cb.answer("Заказ не найден или уже оплачен.", show_alert=True)
        return
    full = int(row["price_rub"])
    async def _rollback():
        try:
            async with pool.acquire() as _c:
                await _c.execute("UPDATE nsgifts_orders SET status='pending' WHERE fk_order_id=$1 AND status='paying'", order_id)
        except Exception:
            pass
    user_coins = await get_coins(uid)
    coins_used = int(min(user_coins, full))
    rest = max(0, full - coins_used)
    if coins_used <= 0:
        await _rollback()
        await cb.answer("Недостаточно монеток.", show_alert=True)
        return
    # Списание монеток и отметка в заказе — ОДНОЙ транзакцией. Раньше это
    # были две отдельные операции: сбой между ними уносил монетки, а в заказе
    # не оставалось coins_spent — фоновый возврат ищет заказы именно по нему и
    # такой заказ не находил. Повторный внешний аудит 29.09.2026, пункт №10.
    if rest <= 0:
        try:
            async with pool.acquire() as _c_fp:
                async with _c_fp.transaction():
                    if not await deduct_coins(uid, full, conn=_c_fp):
                        raise _NoCoins()
                    await _c_fp.execute(
                        "UPDATE fk_orders SET coins_spent=$1, amount_rub=0, "
                        "status='paid', paid_at=NOW() WHERE order_id=$2",
                        full, order_id)
        except _NoCoins:
            await _rollback()
            await cb.answer("Недостаточно монеток.", show_alert=True)
            return
        except Exception as _e_fp:
            logging.error(f"nsg_coins_sbp: оплата монетками {order_id}: {_e_fp}")
            await _rollback()
            await cb.answer("Не получилось провести оплату. Попробуй ещё раз.",
                            show_alert=True)
            return
        await nsgifts_fulfill_after_payment(order_id, uid)
        return
    try:
        async with pool.acquire() as conn:
            async with conn.transaction():
                if not await deduct_coins(uid, coins_used, conn=conn):
                    raise _NoCoins()
                # Остаток к оплате через FK: фиксируем ожидаемую сумму = rest
                # (валидация вебхука) и записываем списанные монетки для
                # авто-возврата, если клиент не доплатит.
                await conn.execute(
                    "UPDATE fk_orders SET amount_rub=$1, coins_spent=$2 WHERE order_id=$3",
                    rest, coins_used, order_id)
    except _NoCoins:
        await _rollback()
        await cb.answer("Недостаточно монеток.", show_alert=True)
        return
    except Exception as _e_cs:
        logging.error(f"nsg_coins_sbp: {order_id}: {_e_cs}")
        await _rollback()
        await cb.answer("Не получилось применить монетки. Попробуй ещё раз.",
                        show_alert=True)
        return
    pay_url = fk_pay_url(rest, order_id)
    new_coins = await get_coins(uid)
    try:
        await cb.message.edit_text(
            f"🪙 <b>Монетки применены!</b>\n\n"
            f"📦 <b>{row['service_name']}</b>\n"
            f"🪙 Монетками: <b>{coins_used} ₽</b> (остаток {new_coins:.0f} ₽)\n"
            f"💳 Доплата СБП: <b>{rest:,} ₽</b>\n\n".replace(",", " ") +
            f"После оплаты код придёт <b>автоматически</b> в этот чат.\n"
            f"🆔 Заказ: <code>{order_id}</code>",
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text=f"💳 Доплатить {rest:,} ₽ через СБП".replace(",", " "), url=pay_url)],
                [InlineKeyboardButton(text="🔄 Проверить оплату", callback_data=f"nsg_check:{order_id}")],
            ]))
    except Exception:
        pass
    try:
        _as_text = (
            f"🪙 <b>App Store: монетки + СБП</b>\n"
            f"👤 {await _who_user(uid)}\n📦 {row['service_name']}\n"
            f"🪙 {coins_used} ₽  💳 СБП {rest} ₽\n🆔 <code>{order_id}</code>\n"
            + await fk_card_line(order_id))
        _as_msg = await bot.send_message(ADMIN_ID, _as_text, parse_mode="HTML")
        try:
            await admin_order_card_track(order_id, _as_msg.message_id, _as_text)
        except Exception as _e_as:
            logging.warning(f"App Store карточка {order_id}: {_e_as}")
    except Exception:
        pass


async def _nsg_menu_text_kb():
    balance_str = "—"
    if rt.nsgifts_client:
        try:
            bal = await asyncio.wait_for(rt.nsgifts_client.check_balance(), timeout=8)
            balance_str = f"${bal:.2f}"
        except Exception:
            balance_str = "не удалось загрузить"
    usd_rate   = await _nsg_usd_rate()
    markup_pct = await _nsg_markup()
    threshold  = await _nsg_threshold()
    text = (
        f"🍎 <b>App Store / iCloud — NS Gifts</b>\n\n"
        f"💰 Баланс кабинета: <b>{balance_str}</b>\n"
        f"💱 Курс USD → ₽: <b>{usd_rate:.0f}</b>\n"
        f"📈 Наценка: <b>{markup_pct:.0f}%</b>\n"
        f"🔔 Алерт при балансе &lt; <b>${threshold:.0f}</b>"
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="💱 Изменить курс USD",      callback_data="adm_nsg_rate")],
        [InlineKeyboardButton(text="📈 Изменить наценку %",     callback_data="adm_nsg_markup")],
        [InlineKeyboardButton(text="🔔 Порог алерта баланса",   callback_data="adm_nsg_threshold")],
        [InlineKeyboardButton(text="🔄 Обновить кеш каталога",  callback_data="adm_nsg_refresh")],
        [InlineKeyboardButton(text="📊 Последние продажи",      callback_data="adm_nsg_sales")],
        [_eib("Главное меню", "back_main")],
    ])
    return text, kb


async def _nsg_refresh_menu(data: dict):
    """Обновляет сообщение-меню NS Gifts на месте после смены курса/наценки/порога."""
    mid  = data.get("nsg_msg_id")
    chat = data.get("nsg_chat")
    if not (mid and chat):
        return
    try:
        text, kb = await _nsg_menu_text_kb()
        await bot.edit_message_text(text, chat_id=chat, message_id=mid,
                                    reply_markup=kb, parse_mode="HTML")
    except Exception:
        pass


@dp.callback_query(F.data == "adm_nsgifts")
async def adm_nsgifts_menu(cb: CallbackQuery):
    if cb.from_user.id != ADMIN_ID:
        await cb.answer("❌ Нет доступа", show_alert=True)
        return
    await cb.answer()
    text, kb = await _nsg_menu_text_kb()
    try:
        await cb.message.edit_text(text, reply_markup=kb, parse_mode="HTML")
    except Exception:
        await cb.message.answer(text, reply_markup=kb, parse_mode="HTML")


@dp.callback_query(F.data == "adm_nsg_rate")
async def adm_nsg_rate_start(cb: CallbackQuery, state: FSMContext):
    if cb.from_user.id != ADMIN_ID: return
    await state.set_state(AdmNsgState.waiting_rate)
    await state.update_data(nsg_msg_id=cb.message.message_id, nsg_chat=cb.message.chat.id)
    usd_rate = await _nsg_usd_rate()
    await cb.message.answer(
        f"💱 Текущий курс: <b>{usd_rate:.0f} ₽/USD</b>\n\n"
        f"Введи новый курс (только число, например <code>98</code>):",
        parse_mode="HTML"
    )
    await cb.answer()


@dp.message(AdmNsgState.waiting_rate, F.text)
async def adm_nsg_rate_set(message: Message, state: FSMContext):
    if message.from_user.id != ADMIN_ID: return
    try:
        val = float(message.text.strip().replace(",", "."))
        assert 50 <= val <= 500
    except Exception:
        await message.answer("❌ Неверный формат. Введи число от 50 до 500:")
        return
    pool = await get_pool()
    async with pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO settings(key,value) VALUES('nsgifts_usd_rate',$1) "
            "ON CONFLICT(key) DO UPDATE SET value=$1", str(val)
        )
    data = await state.get_data()
    await state.clear()
    await message.answer(f"✅ Курс обновлён: <b>{val:.0f} ₽/USD</b>", parse_mode="HTML")
    await _nsg_refresh_menu(data)


@dp.callback_query(F.data == "adm_nsg_markup")
async def adm_nsg_markup_start(cb: CallbackQuery, state: FSMContext):
    if cb.from_user.id != ADMIN_ID: return
    await state.set_state(AdmNsgState.waiting_markup)
    await state.update_data(nsg_msg_id=cb.message.message_id, nsg_chat=cb.message.chat.id)
    markup = await _nsg_markup()
    await cb.message.answer(
        f"📈 Текущая наценка: <b>{markup:.0f}%</b>\n\n"
        f"Введи новую наценку (например <code>20</code>):",
        parse_mode="HTML"
    )
    await cb.answer()


@dp.message(AdmNsgState.waiting_markup, F.text)
async def adm_nsg_markup_set(message: Message, state: FSMContext):
    if message.from_user.id != ADMIN_ID: return
    try:
        val = float(message.text.strip().replace(",", "."))
        assert 0 <= val <= 200
    except Exception:
        await message.answer("❌ Неверный формат. Введи % от 0 до 200:")
        return
    pool = await get_pool()
    async with pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO settings(key,value) VALUES('nsgifts_markup',$1) "
            "ON CONFLICT(key) DO UPDATE SET value=$1", str(val)
        )
    data = await state.get_data()
    await state.clear()
    await message.answer(f"✅ Наценка обновлена: <b>{val:.0f}%</b>", parse_mode="HTML")
    await _nsg_refresh_menu(data)


@dp.callback_query(F.data == "adm_nsg_threshold")
async def adm_nsg_threshold_start(cb: CallbackQuery, state: FSMContext):
    if cb.from_user.id != ADMIN_ID: return
    await state.set_state(AdmNsgState.waiting_threshold)
    await state.update_data(nsg_msg_id=cb.message.message_id, nsg_chat=cb.message.chat.id)
    thr = await _nsg_threshold()
    await cb.message.answer(
        f"🔔 Текущий порог: <b>${thr:.0f}</b>\n\n"
        f"Введи новый порог в USD (например <code>50</code>):",
        parse_mode="HTML"
    )
    await cb.answer()


@dp.message(AdmNsgState.waiting_threshold, F.text)
async def adm_nsg_threshold_set(message: Message, state: FSMContext):
    if message.from_user.id != ADMIN_ID: return
    try:
        val = float(message.text.strip())
        assert 0 <= val <= 10000
    except Exception:
        await message.answer("❌ Введи число:")
        return
    pool = await get_pool()
    async with pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO settings(key,value) VALUES('nsgifts_balance_threshold',$1) "
            "ON CONFLICT(key) DO UPDATE SET value=$1", str(val)
        )
    data = await state.get_data()
    await state.clear()
    await message.answer(f"✅ Порог обновлён: <b>${val:.0f}</b>", parse_mode="HTML")
    await _nsg_refresh_menu(data)


@dp.callback_query(F.data == "adm_nsg_refresh")
async def adm_nsg_refresh_cache(cb: CallbackQuery):
    if cb.from_user.id != ADMIN_ID: return
    from ns_gifts import invalidate_stock_cache, get_apple_categories
    invalidate_stock_cache()
    if not rt.nsgifts_client:
        await cb.answer("⚠️ NS Gifts не инициализирован (проверь переменные NSGIFTS_*).", show_alert=True)
        return
    await cb.answer("Проверяю NS Gifts…")
    _lines = ["🔎 <b>NS Gifts — диагностика</b>"]
    _stock_ok = False; _stock_403 = False
    # Прямой запрос без «глушилки» кеша — чтобы увидеть реальную причину
    try:
        _stock = await rt.nsgifts_client.get_stock()
        _stock_ok = True
        _all = (_stock or {}).get("categories", []) or []
        _apple_named = [c for c in _all if any(
            k in (c.get("category_name", "").lower())
            for k in ("apple", "appstore", "app store", "itunes"))]
        _apple_instock = get_apple_categories(_stock)
        _lines.append(f"✅ get_stock OK · всего категорий: <b>{len(_all)}</b>")
        _lines.append(f"🍎 Apple-категорий: <b>{len(_apple_named)}</b>, в наличии: <b>{len(_apple_instock)}</b>")
        if _apple_named and not _apple_instock:
            _lines.append("⚠️ Apple-категории есть, но <b>все товары out of stock</b> (in_stock=0).")
        elif not _apple_named and _all:
            _names = ", ".join((c.get("category_name", "?")) for c in _all[:10])
            _lines.append(f"⚠️ Apple-категорий не найдено. Категории в каталоге: {_names}")
        elif not _all:
            _lines.append("⚠️ Каталог пуст (0 категорий) — вероятно, доступ/аккаунт.")
    except Exception as _e:
        _stock_403 = "403" in str(_e)
        _lines.append(f"❌ <b>get_stock ошибка:</b> {type(_e).__name__}: {str(_e)[:300]}")
        _lines.append("Похоже на отказ доступа (IP whitelist) или auth. "
                      "Проверь, что ВСЕ 3 статических IP в whitelist NS Gifts.")
    # баланс кабинета
    try:
        _bal = await rt.nsgifts_client.check_balance()
        _lines.append(f"💰 Баланс кабинета: <b>{_bal}$</b>")
    except Exception as _e:
        _lines.append(f"❌ check_balance: {str(_e)[:200]}")
    # диагностика доступа: какой IP видит NS Gifts + идём ли через прокси + маска логина
    _px = getattr(rt.nsgifts_client, "proxy", None)
    _lines.append(f"🔌 Прокси: <b>{'ДА → ' + str(_px) if _px else 'нет (прямое)'}</b>")
    try:
        _login = getattr(rt.nsgifts_client, "login", "") or ""
        _lmask = (_login[:3] + "***" + _login[-2:]) if len(_login) > 5 else "(задан)"
        _lines.append(f"👤 Логин: <b>{_lmask}</b> · User-Id: <b>{getattr(rt.nsgifts_client,'user_id','?')}</b>")
    except Exception:
        pass
    # длины кредов из ПЕРЕМЕННЫХ + флаг скрытых пробелов/переносов + валидность base64
    try:
        from config import NSGIFTS_LOGIN as _RL, NSGIFTS_PASSWORD as _RP, NSGIFTS_API_SECRET as _RS
        def _ws(v):
            v = v or ""
            return " ⚠️лишний пробел/перенос" if v != v.strip() else ""
        _lines.append(f"🔑 Переменные: login len={len(_RL or '')}{_ws(_RL)}, "
                      f"pass len={len(_RP or '')}{_ws(_RP)}, secret len={len(_RS or '')}{_ws(_RS)}")
        import base64 as _b64
        try:
            _b64.b64decode((_RS or '').strip()); _lines.append("🔐 api_secret — валидный base64 ✅")
        except Exception:
            _lines.append("🔐 api_secret — НЕ валидный base64 ❌ (проверь значение переменной)")
    except Exception:
        pass
    try:
        import aiohttp as _ah
        _wl = {"162.220.232.250", "162.220.232.251", "152.55.177.181"}
        _seen = {}
        # пробуем НЕСКОЛЬКО раз: egress-IP на Railway HA варьируется по соединению
        for _ in range(8):
            try:
                async with _ah.ClientSession(timeout=_ah.ClientTimeout(total=10)) as _s:
                    async with _s.get("https://api.ipify.org?format=json", proxy=_px or None) as _ipr:
                        _ip = (await _ipr.json()).get("ip", "?")
                _seen[_ip] = _seen.get(_ip, 0) + 1
            except Exception:
                pass
        if _seen and _px:
            # Режим ПРОКСИ: весь трафик NS Gifts идёт через прокси, egress = IP прокси.
            # Именно этот IP и должен быть в whitelist NS Gifts (не Railway-адреса).
            _only_ip = next(iter(_seen)) if len(_seen) == 1 else None
            for _ip, _n in sorted(_seen.items(), key=lambda x: -x[1]):
                _lines.append(f"🌐 egress IP (через прокси): <b>{_ip}</b> ×{_n}")
            if _stock_ok:
                _lines.append("✅ Прокси работает и NS Gifts принял запрос. Этот IP и должен быть в whitelist.")
            elif _stock_403:
                _lines.append(
                    f"🚨 <b>403 через прокси</b> — IP прокси <code>{_only_ip or '?'}</code> "
                    f"НЕ в whitelist NS Gifts. Добавь именно <b>{_only_ip or 'этот IP'}</b> в whitelist NS Gifts.")
            else:
                _lines.append("Прокси активен. Если get_stock даёт ошибку — смотри её выше.")
        elif _seen:
            _bad = [ip for ip in _seen if ip not in _wl]
            for _ip, _n in sorted(_seen.items(), key=lambda x: -x[1]):
                _mark = "✅ ожидается в whitelist" if _ip in _wl else "❌ НЕ в нашем списке"
                _lines.append(f"🌐 egress IP: <b>{_ip}</b> ×{_n} — {_mark}")
            # КЛЮЧЕВОЕ: значок ✅ означает лишь «этот IP МЫ считаем белым», а не что NS Gifts
            # реально его принял. Если get_stock упал с 403, а запрос ушёл с «нашего» IP —
            # значит именно ЭТОТ IP по факту НЕ добавлен в whitelist на стороне NS Gifts.
            if _stock_403 and not _bad and len(_seen) == 1:
                _only_ip = next(iter(_seen))
                _lines.append(
                    f"🚨 <b>Вход упал с 403, а весь трафик уходит с {_only_ip}</b> — значит "
                    f"именно <code>{_only_ip}</code> по факту НЕ в whitelist NS Gifts (несмотря на ✅). "
                    f"Добавь <b>{_only_ip}</b> в whitelist на стороне NS Gifts. "
                    f"Раньше работало, когда egress был другим IP из тройки — значит из 3 адресов "
                    f"реально добавлен не весь набор. Добавь ВСЕ три: "
                    f"162.220.232.250, 162.220.232.251, 152.55.177.181."
                )
            elif _bad:
                _lines.append("⚠️ <b>Есть egress-IP вне нашего списка</b> — вероятно, новый IP Railway. "
                              "Добавь его в whitelist NS Gifts.")
            elif _stock_ok:
                _lines.append("Доступ есть, всё ок.")
        else:
            _lines.append("🌐 egress IP: не удалось определить")
    except Exception as _e:
        _lines.append(f"🌐 outbound IP: не удалось определить ({str(_e)[:80]})")
    try:
        await cb.message.answer("\n".join(_lines), parse_mode="HTML")
    except Exception:
        await cb.message.answer("\n".join(_lines))


@dp.callback_query(F.data == "adm_nsg_sales")
async def adm_nsg_sales(cb: CallbackQuery):
    if cb.from_user.id != ADMIN_ID: return
    pool = await get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch("""
            SELECT user_id, service_name, price_rub, status, created_at
            FROM nsgifts_orders
            ORDER BY created_at DESC LIMIT 20
        """)
    if not rows:
        await cb.answer("Продаж пока нет", show_alert=True)
        return
    lines = ["📊 <b>Последние 20 продаж App Store:</b>\n"]
    for r in rows:
        icon = "✅" if r["status"] == "fulfilled" else ("❌" if r["status"] == "failed" else "⏳")
        lines.append(
            f"{icon} <code>{r['user_id']}</code> · {r['service_name']} · "
            f"{r['price_rub']} ₽ · {r['status']}"
        )
    total = sum(r["price_rub"] or 0 for r in rows if r["status"] == "fulfilled")
    lines.append(f"\n💰 Сумма выполненных: <b>{total:,} ₽</b>".replace(",", " "))
    await cb.message.answer("\n".join(lines), parse_mode="HTML")
    await cb.answer()


# ──────────────────────────────────────────────────────────────────────────────
#  Вспомогательная: сохранить FK-заказ (адаптер для совместимости)
#  Скопируй или проверь что fk_save_order уже есть в bot.py.
#  Если нет — добавь:
# ──────────────────────────────────────────────────────────────────────────────



# ── Диагностика NS Gifts (только админ): /nsg_test ───────────────────────────
@dp.message(F.text == "/nsg_test", StateFilter("*"))
async def nsg_test(message: Message):
    if message.from_user.id != ADMIN_ID:
        return
    ok = lambda v: "✅" if v else "❌ пусто"
    lines = [
        "🔎 <b>NS Gifts — диагностика</b>\n",
        f"USER_ID: {ok(NSGIFTS_USER_ID)}",
        f"LOGIN: {ok(NSGIFTS_LOGIN)}",
        f"PASSWORD: {ok(NSGIFTS_PASSWORD)}",
        f"API_SECRET: {ok(NSGIFTS_API_SECRET)}",
        f"PROXY: {'задан' if WEBSHARE_PROXY else 'нет'}",
        f"client init: {'✅' if rt.nsgifts_client else '❌ НЕ инициализирован'}",
    ]
    await message.answer("\n".join(lines), parse_mode="HTML")

    if not rt.nsgifts_client:
        await message.answer(
            "⚠️ client = None → не заданы env-переменные NSGIFTS_* на Railway "
            "(нужны USER_ID, LOGIN, PASSWORD, API_SECRET). Добавь и перезапусти сервис."
        )
        return

    # Баланс (проверка авторизации/подписи/прокси)
    try:
        bal = await rt.nsgifts_client.check_balance()
        await message.answer(f"💰 Баланс NS Gifts: <b>${bal:.4f}</b>", parse_mode="HTML")
    except Exception as e:
        await message.answer(
            f"❌ check_balance упал (авторизация/подпись/прокси):\n<code>{str(e)[:500]}</code>",
            parse_mode="HTML"
        )

    # Каталог (наличие Apple-категорий с товаром)
    try:
        from ns_gifts import get_apple_categories
        stock = await rt.nsgifts_client.get_stock()
        cats_all = stock.get("categories", [])
        apple = get_apple_categories(stock)
        sample = ""
        if apple:
            c = apple[0]
            svcs = [s for s in c.get("services", []) if s.get("in_stock", 0) > 0]
            sample = f"\nПример: {c.get('category_name')} — товаров в наличии: {len(svcs)}"
        await message.answer(
            f"📦 Каталог: всего категорий {len(cats_all)}, "
            f"Apple-категорий с товаром: <b>{len(apple)}</b>{sample}",
            parse_mode="HTML"
        )
    except Exception as e:
        await message.answer(
            f"❌ get_stock упал:\n<code>{str(e)[:500]}</code>", parse_mode="HTML"
        )


# ── /nsg_set КУРС НАЦЕНКА — задать курс и нацен, цены пересчитаются для всех регионов ──
@dp.message(F.text.startswith("/nsg_set"), StateFilter("*"))
async def nsg_set(message: Message):
    if message.from_user.id != ADMIN_ID:
        return
    parts = (message.text or "").split()
    if len(parts) < 3:
        await message.answer(
            "Формат: <code>/nsg_set КУРС НАЦЕНКА</code>\n"
            "Например: <code>/nsg_set 90 18</code> — курс 90 ₽/$, наценка 18%.\n\n"
            "<i>Цена клиенту считается автоматически по каждому региону:</i>\n"
            "<i>закупка_$ × курс × (1 + наценка/100), округление до красивого числа.</i>",
            parse_mode="HTML"
        )
        return
    try:
        rate   = float(parts[1].replace(",", "."))
        markup = float(parts[2].replace(",", "."))
        assert 50 <= rate <= 500 and 0 <= markup <= 100
    except Exception:
        await message.answer("❌ Неверные значения. Курс 50–500, наценка 0–100. Пример: /nsg_set 90 18")
        return
    await set_setting("nsgifts_usd_rate", str(rate))
    await set_setting("nsgifts_markup", str(markup))
    await message.answer(
        f"✅ Готово!\nКурс: <b>{rate:.0f} ₽/$</b>\nНаценка: <b>{markup:.0f}%</b>\n\n"
        f"Цены пересчитались для всех регионов автоматически. Проверь в магазине 🍎",
        parse_mode="HTML"
    )


# ── Инструкция: как сменить регион Apple ID ──────────────────────────────────
@dp.callback_query(F.data == "nsg_region_help")
async def nsg_region_help(cb: CallbackQuery):
    await cb.answer()
    text = (
        "🌍 <b>Как сменить регион Apple ID</b>\n\n"
        "Код активируется только на Apple ID <b>того же региона</b>, что и карта. "
        "Если у тебя стоит другой регион (например, Россия) — смени его:\n\n"
        "1. <b>Настройки</b> → нажми на своё <b>имя</b> вверху\n"
        "2. <b>«Медиаматериалы и покупки»</b> → <b>«Просмотреть»</b> → <b>«Страна/регион»</b>\n"
        "3. <b>«Изменить страну или регион»</b> → выбери нужную (напр. США)\n"
        "4. Прими условия, в способе оплаты выбери <b>«Нет»</b> (None), введи любой адрес и номер телефона\n"
        "5. Готово — теперь можно активировать код 🎉\n\n"
        "⚠️ <b>Перед сменой региона важно:</b>\n"
        "• Баланс старого региона нужно потратить — Apple требует баланс <b>0</b> для смены.\n"
        "• Активные подписки (Apple Music, iCloud+, подписки в приложениях) могут "
        "<b>слететь</b> — после смены их придётся оформить заново.\n"
        "• Скачанные приложения останутся, но обновления некоторых могут быть недоступны в новом регионе.\n"
        "• Семейный доступ может сброситься.\n\n"
        "💡 <b>Совет:</b> многие заводят <b>отдельный Apple ID</b> под нужный регион, "
        "чтобы не трогать основной аккаунт.\n\n"
        "Нужна помощь — пиши @neirosetkaalex 🙌"
    )
    await cb.message.answer(text, parse_mode="HTML")



# ── Промокод для App Store в чате (02.12.2026) ─────────────────────────
from states import NsgPromoState


@dp.callback_query(F.data.startswith("nsg_promo:"))
async def nsg_promo_ask(cb: CallbackQuery, state: FSMContext):
    _, sid, cid = cb.data.split(":")
    await state.set_state(NsgPromoState.waiting_code)
    await state.update_data(nsg_promo_target=f"{sid}:{cid}")
    await cb.answer()
    await cb.message.answer(
        "🎟 Отправьте промокод одним сообщением.",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(
            text="Отмена", callback_data=f"nsg_promo_cancel:{sid}:{cid}")]]))


@dp.callback_query(F.data.startswith("nsg_promo_cancel:"))
async def nsg_promo_cancel(cb: CallbackQuery, state: FSMContext):
    await state.set_state(None)
    await cb.answer("Отменено")
    try:
        await cb.message.delete()
    except Exception:
        pass


@dp.callback_query(F.data.startswith("nsg_promo_off:"))
async def nsg_promo_off(cb: CallbackQuery, state: FSMContext):
    _, sid, cid = cb.data.split(":")
    await state.update_data(nsg_promo=None)
    cb = cb.model_copy(update={"data": f"nsg_svc:{sid}:{cid}"})
    await nsg_svc(cb, state)


@dp.message(NsgPromoState.waiting_code)
async def nsg_promo_input(message: Message, state: FSMContext):
    code = (message.text or "").strip().upper()[:32]
    data = await state.get_data()
    target = data.get("nsg_promo_target") or ""
    if not code or code.startswith("/") or ":" not in target:
        await state.set_state(None)
        return
    from common import _appstore_promo_pct
    pct, err = await _appstore_promo_pct(code, message.from_user.id)
    if not pct:
        await message.answer(f"❌ {err}\n\nОтправьте другой промокод или нажмите «Отмена».")
        return
    await state.set_state(None)
    await state.update_data(nsg_promo=code)
    sid, cid = target.split(":")
    # Перерисовываем экран заказа уже со скидкой.
    from aiogram.types import CallbackQuery as _CQ
    msg = await message.answer("⏳ Пересчитываю цену…")
    fake = _CQ(id="0", from_user=message.from_user, chat_instance="0",
               message=msg, data=f"nsg_svc:{sid}:{cid}")
    await nsg_svc(fake.as_(message.bot), state)
