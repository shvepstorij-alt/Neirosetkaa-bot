# -*- coding: utf-8 -*-
"""Подписка закончилась и не продлена: одно сообщение на третий день (24.12.2026).

Главное правило владельца: тому, кто уже продлил, не писать, иначе человек начнёт
сомневаться в своей оплате. Поэтому одной отметки is_active мало (при смене тарифа она
остаётся). Молчим, если по этому сервису есть любая более поздняя подписка ИЛИ оплата,
в том числе на другой тариф, если человек пополнил App Store (подписку мог продлить оттуда сам)
или оплатил «Другой сервис», а также если висит свежий неоплаченный заказ.
Пополнения, коды и разовые услуги подпиской не считаем.
Выключатель и результат: /admin → «Закончилась подписка».
"""
import asyncio
import logging
from html import escape

from aiogram import F
from aiogram.exceptions import TelegramForbiddenError, TelegramRetryAfter
from aiogram.types import CallbackQuery, InlineKeyboardButton as Button, InlineKeyboardMarkup

import emoji_set
from config import ADMIN_ID, PERSONAL_USERNAME, SHOP_CATALOG, bot, dp
from db import get_pool, get_setting, set_setting
from unpaid_reminder import quiet

ON = "expired_remind"

SCHEMA = """CREATE TABLE IF NOT EXISTS expired_reminders (
    sub_id      INTEGER PRIMARY KEY,
    user_id     BIGINT NOT NULL,
    service_key TEXT NOT NULL,
    stopped     BOOLEAN NOT NULL DEFAULT FALSE,
    sent_at     TIMESTAMP NOT NULL DEFAULT (now() AT TIME ZONE 'utc')
)"""
INDEX = "CREATE INDEX IF NOT EXISTS expired_reminders_user ON expired_reminders(user_id, sent_at)"
_UTC = "(now() AT TIME ZONE 'utc')"


def _fam(col: str) -> str:
    """Семейство сервиса: chatgpt и chatgpt_12a32 — одно, разный регистр — одно."""
    return f"CASE WHEN lower({col}) LIKE 'telegram%' THEN 'telegram' ELSE split_part(lower({col}),'_',1) END"


# Подписка s не продлена: ни новой подписки, ни оплаты, ни заказа в работе.
NOT_RENEWED = f"""
      NOT EXISTS (SELECT 1 FROM user_subscriptions x WHERE x.user_id=s.user_id AND x.id<>s.id
                  AND {_fam('x.service_key')}={_fam('s.service_key')}
                  AND (x.started_at>s.started_at OR x.expires_at>s.expires_at))
      AND NOT EXISTS (SELECT 1 FROM fk_orders o WHERE o.user_id=s.user_id
                  AND ({_fam("split_part(o.pack,':',2)")}={_fam('s.service_key')}
                       OR (lower(s.service_key) LIKE 'telegram%' AND o.pack LIKE 'gft:premium%'))
                  AND ((o.status IN ('paid','refunded') AND COALESCE(o.paid_at,o.created_at)>s.started_at+interval '1 hour')
                       OR (o.status='pending' AND o.created_at>{_UTC}-interval '3 days')))
      AND NOT EXISTS (SELECT 1 FROM fk_orders o WHERE o.user_id=s.user_id AND o.status='paid'
                  AND (COALESCE(o.paid_at,o.created_at)>{_UTC}-interval '1 day'
                       OR ((o.pack LIKE 'nsg:%' OR o.pack LIKE 'shop:svc%' OR o.pack ILIKE 'shop:icloud%')
                           AND COALESCE(o.paid_at,o.created_at)>s.started_at+interval '1 hour')))"""

ONE_OFF = """(lower(s.service_key) ~ '^(router|svc_|icloud|appstore|gta_|teora|chatgpt_)'
      OR s.plan_name ILIKE '%кредит%' OR s.plan_name ILIKE '%kyc%' OR s.plan_name LIKE '%$%')"""

CLAIM = f"""INSERT INTO expired_reminders(sub_id,user_id,service_key)
    SELECT DISTINCT ON (s.user_id) s.id,s.user_id,s.service_key FROM user_subscriptions s
    WHERE s.is_active AND s.expires_at < {_UTC}-interval '3 days' AND s.expires_at > {_UTC}-interval '5 days'
      AND NOT {ONE_OFF} AND s.service_key = ANY($1::text[]) AND {NOT_RENEWED}
      AND EXISTS (SELECT 1 FROM users u WHERE u.user_id=s.user_id AND u.is_blocked=0 AND NOT u.bc_blocked)
      AND NOT EXISTS (SELECT 1 FROM expired_reminders r WHERE r.user_id=s.user_id
                      AND (r.sent_at > {_UTC}-interval '14 days' OR (r.stopped AND r.service_key=s.service_key)))
    ORDER BY s.user_id, s.expires_at DESC LIMIT 15
    ON CONFLICT DO NOTHING RETURNING sub_id"""

SUB = f"SELECT s.id,s.user_id,s.service_key,s.service_name,s.plan_name,s.expires_at FROM user_subscriptions s WHERE s.id=$1 AND s.is_active AND {NOT_RENEWED}"

STATS = f"""SELECT count(*) people, count(*) FILTER (WHERE r.stopped) stopped, count(p.s) returned,
      COALESCE(sum(p.s),0)::bigint revenue
    FROM expired_reminders r LEFT JOIN LATERAL (
      SELECT sum(o.amount_rub) s FROM fk_orders o WHERE o.user_id=r.user_id AND o.status='paid'
        AND {_fam("split_part(o.pack,':',2)")}={_fam('r.service_key')}
        AND o.paid_at>r.sent_at AND o.paid_at<r.sent_at+interval '7 days') p ON TRUE
    WHERE r.sent_at > {_UTC}-interval '30 days'"""


def sellable() -> list:
    """Сервисы, которые сейчас можно купить: звать продлевать снятое с продажи нельзя."""
    return [k for k, v in SHOP_CATALOG.items() if isinstance(v, dict) and v.get("plans")]


def build(sub) -> tuple:
    key = sub["service_key"]
    svc = SHOP_CATALOG.get(key) or {}
    name = sub["service_name"] or svc.get("name") or "Подписка"
    plan = (sub["plan_name"] or "").strip()
    if plan and plan.lower() not in name.lower():
        name += f" {plan}"
    eid = svc.get("emoji_id") or emoji_set.eid(emoji_set.SERVICES.get(key, ""))
    icon = f'<tg-emoji emoji-id="{eid}">🤖</tg-emoji>' if eid else "📦"
    text = ("🔄 <b>Подписка закончилась</b>\n\n"
            f"{icon} <b>{escape(name[:90])}</b> · до {sub['expires_at']:%d.%m.%Y}\n\n"
            "Если она ещё нужна, продлить можно по кнопке ниже: там актуальные тарифы и цены.\n\n"
            "<i>Уже продлил в другом месте или больше не пользуешься? Тогда ничего делать не нужно.</i>")
    rows = [[Button(text="🔄 Продлить", callback_data=f"shop_renew:{key}"[:64], style="success")],
            [Button(text="💬 Задать вопрос", url=f"https://t.me/{PERSONAL_USERNAME}")],
            [Button(text="Не напоминать", callback_data=f"exp:stop:{sub['id']}")]]
    return text, InlineKeyboardMarkup(inline_keyboard=rows)


async def _send(pool, sub_id: int) -> bool:
    sub = await pool.fetchrow(SUB, sub_id)      # перед самой отправкой проверяем продление ещё раз
    if not sub:
        return False
    text, kb = build(sub)
    for attempt in range(2):
        try:
            await bot.send_message(sub["user_id"], text, reply_markup=kb, parse_mode="HTML")
            logging.info("expired reminder: uid=%s sub=%s %s", sub["user_id"], sub_id, sub["service_key"])
            return True
        except TelegramRetryAfter as e:
            if attempt:
                break
            await asyncio.sleep(min(e.retry_after, 60))
        except TelegramForbiddenError:
            await pool.execute("UPDATE expired_reminders SET stopped=TRUE WHERE sub_id=$1", sub_id)
            return False
        except Exception as e:
            logging.warning("expired reminder sub=%s: %s", sub_id, e)
            break
    return False


async def run_once(pool) -> int:
    """Строка занимается ДО отправки: при сбое лучше промолчать, чем написать дважды."""
    if await get_setting(ON, "0") != "1" or await get_setting("maintenance") == "1" or quiet():
        return 0
    sent = 0
    for r in await pool.fetch(CLAIM, sellable()):
        sent += await _send(pool, r["sub_id"])
        await asyncio.sleep(0.2)
    return sent


async def expired_reminder_loop():
    await asyncio.sleep(150)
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
            logging.exception("expired_reminder_loop")
        await asyncio.sleep(600)


@dp.callback_query(F.data.startswith("exp:stop:"))
async def expired_stop(cb: CallbackQuery):
    sid = cb.data.rpartition(":")[2]
    if sid.isdigit():
        pool = await get_pool()
        await pool.execute("UPDATE expired_reminders SET stopped=TRUE WHERE user_id=$1 AND sub_id=$2",
                           cb.from_user.id, int(sid))
    await cb.answer("Хорошо, об этой подписке больше не напомню")
    try:
        rows = cb.message.reply_markup.inline_keyboard[:-1]
        await cb.message.edit_reply_markup(reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
    except Exception:
        logging.debug("expired_stop: не удалось убрать кнопку", exc_info=True)


async def _panel() -> tuple:
    on = await get_setting(ON, "0") == "1"
    pool = await get_pool()
    await pool.execute(SCHEMA)
    s = await pool.fetchrow(STATS)
    money = f"{s['revenue']:,}".replace(",", " ")
    text = (f"🔄 <b>Закончилась подписка</b>\n\nНапоминания: <b>{'включены ✅' if on else 'выключены'}</b>\n"
            "Одно сообщение на третий день после окончания. Тем, кто продлил или сменил тариф, не приходит. "
            "С 22:00 до 10:00 МСК бот молчит.\n\n"
            f"<b>За 30 дней</b>\n👤 Напомнили: <b>{s['people']}</b>\n"
            f"✅ Продлили в течение недели: <b>{s['returned']}</b> на <b>{money} ₽</b>\n"
            f"🚫 Отказались или заблокировали бота: {s['stopped']}")
    return text, InlineKeyboardMarkup(inline_keyboard=[
        [Button(text="Выключить" if on else "Включить", callback_data=f"adm_expired:{'off' if on else 'on'}",
                style="danger" if on else "success")],
        [Button(text="⬅️ Назад", callback_data="adm_back")]])


@dp.callback_query(F.data.startswith("adm_expired"))
async def adm_expired(cb: CallbackQuery):
    if cb.from_user.id != ADMIN_ID:
        await cb.answer("❌ Нет доступа", show_alert=True)
        return
    await cb.answer()
    action = cb.data.partition(":")[2]
    if action in ("on", "off"):
        await set_setting(ON, "1" if action == "on" else "0")
    text, kb = await _panel()
    try:
        await cb.message.edit_text(text, reply_markup=kb, parse_mode="HTML")
    except Exception:
        await cb.message.answer(text, reply_markup=kb, parse_mode="HTML")
