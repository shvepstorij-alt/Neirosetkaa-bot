# -*- coding: utf-8 -*-
"""Напоминание о неоплаченном заказе (24.12.2026).

Два касания: примерно через час и через сутки после создания счёта, потом тишина.
Не пишем, если человек после этого что-то оплатил, нажал «Не напоминать», заблокировал
бота или уже получал напоминание за последние три дня. Ночью по Москве молчим.
Заказы, созданные до включения, не трогаем: иначе включение разослало бы старые долги.
Переключатель и результат: /admin → «Неоплаченные заказы».
"""
import asyncio
import logging
from datetime import datetime, timedelta, timezone
from html import escape

from aiogram import F
from aiogram.exceptions import TelegramForbiddenError, TelegramRetryAfter
from aiogram.types import CallbackQuery, InlineKeyboardButton as Button, InlineKeyboardMarkup, WebAppInfo

import emoji_set
from config import ADMIN_ID, PERSONAL_USERNAME, SHOP_CATALOG, WEBAPP_BASE_URL, bot, dp, webapp_url
from db import get_pool, get_setting, set_setting

MSK = timezone(timedelta(hours=3))
QUIET_FROM, QUIET_TO = 22, 10          # с 22:00 до 10:00 МСК не пишем
ON, SINCE = "unpaid_remind", "unpaid_remind_since"

SCHEMA = """CREATE TABLE IF NOT EXISTS unpaid_reminders (
    order_id TEXT PRIMARY KEY,
    user_id  BIGINT NOT NULL,
    step     SMALLINT NOT NULL DEFAULT 1,
    stopped  BOOLEAN NOT NULL DEFAULT FALSE,
    sent_at  TIMESTAMP NOT NULL DEFAULT (now() AT TIME ZONE 'utc'),
    step2_at TIMESTAMP
)"""
INDEX = "CREATE INDEX IF NOT EXISTS unpaid_reminders_user ON unpaid_reminders(user_id, sent_at)"

_NOT_PAID = """NOT EXISTS (SELECT 1 FROM fk_orders x WHERE x.user_id=o.user_id AND x.status IN ('paid','refunded')
        AND COALESCE(x.paid_at,x.created_at) > o.created_at - interval '10 minutes')"""
_REACHABLE = "EXISTS (SELECT 1 FROM users u WHERE u.user_id=o.user_id AND u.is_blocked=0 AND NOT u.bc_blocked)"
_UTC = "(now() AT TIME ZONE 'utc')"

# Окно 14 часов, а не час: заказ, брошенный вечером, ждёт утра.
CLAIM_1 = f"""INSERT INTO unpaid_reminders(order_id,user_id)
    SELECT o.order_id,o.user_id FROM fk_orders o
    WHERE o.status='pending' AND o.amount_rub>0 AND o.created_at>=$1
      AND o.created_at < {_UTC}-interval '1 hour' AND o.created_at > {_UTC}-interval '14 hours'
      AND (split_part(o.pack,':',1) IN ('shop','nsg','gft') OR o.pack ~ '^p[0-9]+$')
      AND {_NOT_PAID} AND {_REACHABLE}
      AND NOT EXISTS (SELECT 1 FROM fk_orders n WHERE n.user_id=o.user_id AND n.status='pending'
                      AND (n.created_at,n.order_id)>(o.created_at,o.order_id))
      AND NOT EXISTS (SELECT 1 FROM unpaid_reminders r WHERE r.user_id=o.user_id
                      AND r.sent_at > {_UTC}-interval '3 days')
    ORDER BY o.created_at LIMIT 30
    ON CONFLICT DO NOTHING RETURNING order_id"""

CLAIM_2 = f"""UPDATE unpaid_reminders r SET step=2, step2_at={_UTC} FROM fk_orders o
    WHERE o.order_id=r.order_id AND r.step=1 AND NOT r.stopped AND o.status='pending'
      AND o.created_at < {_UTC}-interval '24 hours' AND o.created_at > {_UTC}-interval '60 hours'
      AND r.sent_at < {_UTC}-interval '12 hours'
      AND {_NOT_PAID} AND {_REACHABLE}
    RETURNING r.order_id"""

ORDER = """SELECT o.order_id,o.user_id,o.amount_rub,o.pack,n.service_name ns_name FROM fk_orders o
    LEFT JOIN nsgifts_orders n ON n.fk_order_id=o.order_id WHERE o.order_id=$1 AND o.status='pending' LIMIT 1"""

STATS = """SELECT count(*) people, count(*) FILTER (WHERE r.step=2) twice, count(*) FILTER (WHERE r.stopped) stopped,
      count(p.s) returned, COALESCE(sum(p.s),0)::bigint revenue
    FROM unpaid_reminders r LEFT JOIN LATERAL (
      SELECT sum(x.amount_rub) s FROM fk_orders x WHERE x.user_id=r.user_id AND x.status='paid'
        AND x.paid_at>r.sent_at AND x.paid_at<r.sent_at+interval '3 days') p ON TRUE
    WHERE r.sent_at > (now() AT TIME ZONE 'utc')-interval '30 days'"""

_GIFTS = {"stars": ("Telegram Stars", "tgstars", "⭐"), "premium": ("Telegram Premium", "telegram", "💎"),
          "steam": ("Пополнение Steam", "steam", "🎮"), "esim": ("eSIM", "esim", "📶"), "vps": ("Аренда VPS", "vps", "🖥")}


def quiet(now=None) -> bool:
    h = (now or datetime.now(MSK)).astimezone(MSK).hour
    return h >= QUIET_FROM or h < QUIET_TO


def describe(pack: str, ns_name: str = "") -> tuple:
    """pack заказа → (название, ключ карточки в мини-аппке или '', эмодзи с тегом)."""
    parts = (pack or "").split(":")
    if parts[0] == "shop" and len(parts) > 1:
        svc = SHOP_CATALOG.get(parts[1]) or {}
        name = svc.get("name") or "Подписка"
        plan = ":".join(parts[3:]).strip()
        if plan and plan.lower() not in name.lower():
            name += f" {plan}"
        eid = svc.get("emoji_id") or emoji_set.eid(emoji_set.SERVICES.get(parts[1], ""))
        icon = f'<tg-emoji emoji-id="{eid}">🤖</tg-emoji>' if eid else "🛍"
        return name, parts[1] if svc.get("plans") else "", icon
    if parts[0] == "gft" and len(parts) > 1:
        for key, val in _GIFTS.items():
            if parts[1].startswith(key):
                return val
    if parts[0] == "nsg":
        return ns_name or "Пополнение App Store / iCloud", "Icloud", "🍎"
    if parts[0][:1] == "p" and parts[0][1:].isdigit():
        return "Кредиты на генерации", "menu_buy", "🪙"
    return "Заказ в магазине", "", "🛍"


def build(row, step: int) -> tuple:
    name, target, icon = describe(row["pack"], row["ns_name"] or "")
    price = f"{int(row['amount_rub']):,}".replace(",", " ")
    item = f"{icon} <b>{escape(name[:90])}</b> · {price} ₽"
    if step == 1:
        text = ("⏳ <b>Заказ ждёт оплаты</b>\n\n" + item + "\n\n"
                "Похоже, оплата не дошла до конца. К заказу можно вернуться по кнопке ниже.\n\n"
                "💬 Что-то не получилось? Напиши, разберёмся вместе.\n\n"
                "<i>Если оплата уже прошла, ничего делать не нужно: бот сам проверяет платежи.</i>")
    else:
        text = ("🛒 <b>Заказ ещё нужен?</b>\n\n" + item + "\n\n"
                "Он так и остался неоплаченным. Если передумал, всё в порядке. "
                "Если нет, оформить его можно по кнопке ниже.\n\n"
                "<i>Больше об этом заказе не напомню.</i>")
    label = "Вернуться к заказу" if step == 1 else "Оформить заказ"
    if target == "menu_buy":
        main = Button(text=f"💳 {label}", callback_data="menu_buy", style="success")
    elif WEBAPP_BASE_URL:
        url = webapp_url("/webapp/shop", svc=target) if target else webapp_url("/webapp/shop")
        main = Button(text=f"💳 {label}", web_app=WebAppInfo(url=url), style="success")
    else:
        main = Button(text=f"💳 {label}", callback_data="menu_shop", style="success")
    rows = [[main], [Button(text="💬 Помощь с оплатой", url=f"https://t.me/{PERSONAL_USERNAME}")]]
    if step == 1:
        rows.append([Button(text="Не напоминать", callback_data=f"unp:stop:{row['order_id']}"[:64])])
    return text, InlineKeyboardMarkup(inline_keyboard=rows)


async def _send(pool, order_id: str, step: int) -> bool:
    row = await pool.fetchrow(ORDER, order_id)     # перечитываем: мог оплатить только что
    if not row:
        return False
    text, kb = build(row, step)
    for attempt in range(2):
        try:
            await bot.send_message(row["user_id"], text, reply_markup=kb, parse_mode="HTML")
            logging.info("unpaid reminder %s: uid=%s order=%s", step, row["user_id"], order_id)
            return True
        except TelegramRetryAfter as e:
            if attempt:
                break
            await asyncio.sleep(min(e.retry_after, 60))
        except TelegramForbiddenError:
            await pool.execute("UPDATE unpaid_reminders SET stopped=TRUE WHERE order_id=$1", order_id)
            return False
        except Exception as e:
            logging.warning("unpaid reminder %s order=%s: %s", step, order_id, e)
            break
    return False


async def run_once(pool) -> int:
    """Один проход. Строка занимается ДО отправки: при сбое лучше промолчать, чем написать дважды."""
    if await get_setting(ON, "0") != "1" or await get_setting("maintenance") == "1" or quiet():
        return 0
    try:
        since = datetime.fromisoformat(await get_setting(SINCE, ""))
    except ValueError:
        return 0
    sent = 0
    for step, sql, args in ((1, CLAIM_1, (since,)), (2, CLAIM_2, ())):
        for r in await pool.fetch(sql, *args):
            sent += await _send(pool, r["order_id"], step)
            await asyncio.sleep(0.2)
    return sent


async def unpaid_reminder_loop():
    await asyncio.sleep(90)
    ready = False
    while True:
        try:
            pool = await get_pool()
            if not ready:
                await pool.execute(SCHEMA)
                await pool.execute(INDEX)
                ready = True
            await run_once(pool)
        except Exception:
            logging.exception("unpaid_reminder_loop")
        await asyncio.sleep(120)


@dp.callback_query(F.data.startswith("unp:stop:"))
async def unpaid_stop(cb: CallbackQuery):
    pool = await get_pool()
    # Только свой заказ. Длинный номер мог обрезаться до 64 байт, поэтому сверяем начало.
    await pool.execute("UPDATE unpaid_reminders SET stopped=TRUE WHERE user_id=$1 AND starts_with(order_id,$2)",
                       cb.from_user.id, cb.data[len("unp:stop:"):])
    await cb.answer("Хорошо, об этом заказе больше не напомню")
    try:
        rows = cb.message.reply_markup.inline_keyboard[:-1]
        await cb.message.edit_reply_markup(reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
    except Exception:
        logging.debug("unpaid_stop: не удалось убрать кнопку", exc_info=True)


async def _panel() -> tuple:
    on = await get_setting(ON, "0") == "1"
    pool = await get_pool()
    await pool.execute(SCHEMA)
    s = await pool.fetchrow(STATS)
    money = f"{s['revenue']:,}".replace(",", " ")
    text = (f"⏳ <b>Неоплаченные заказы</b>\n\nНапоминания: <b>{'включены ✅' if on else 'выключены'}</b>\n"
            "Первое через час, второе через сутки. С 22:00 до 10:00 МСК бот молчит.\n\n"
            f"<b>За 30 дней</b>\n👤 Напомнили: <b>{s['people']}</b> (дважды: {s['twice']})\n"
            f"✅ Оплатили в течение 3 дней: <b>{s['returned']}</b> на <b>{money} ₽</b>\n"
            f"🚫 Отказались или заблокировали бота: {s['stopped']}")
    return text, InlineKeyboardMarkup(inline_keyboard=[
        [Button(text="Выключить" if on else "Включить", callback_data=f"adm_unpaid:{'off' if on else 'on'}",
                style="danger" if on else "success")],
        [Button(text="👁 Показать, как выглядит", callback_data="adm_unpaid:show")],
        [Button(text="⬅️ Назад", callback_data="adm_back")]])


@dp.callback_query(F.data.startswith("adm_unpaid"))
async def adm_unpaid(cb: CallbackQuery):
    if cb.from_user.id != ADMIN_ID:
        await cb.answer("❌ Нет доступа", show_alert=True)
        return
    action = cb.data.partition(":")[2]
    await cb.answer()
    if action == "show":
        demo = dict(order_id="demo", user_id=ADMIN_ID, amount_rub=1990, pack="shop:chatgpt:0:Plus", ns_name="")
        for step in (1, 2):
            text, kb = build(demo, step)
            await cb.message.answer(text, reply_markup=kb, parse_mode="HTML")
        return
    if action in ("on", "off"):
        if action == "on":     # отсчёт заново: старые брошенные заказы не поднимаем
            await set_setting(SINCE, datetime.now(timezone.utc).replace(tzinfo=None).isoformat())
        await set_setting(ON, "1" if action == "on" else "0")
    text, kb = await _panel()
    try:
        await cb.message.edit_text(text, reply_markup=kb, parse_mode="HTML")
    except Exception:
        await cb.message.answer(text, reply_markup=kb, parse_mode="HTML")
