# -*- coding: utf-8 -*-
"""Раз в день, после 10:00 МСК: владельцу список оплаченных заказов без выдачи (30.12.2026).

О таком заказе бот и раньше писал один раз, но сообщение тонуло в ленте. Здесь заказ
остаётся в списке, пока его не выдали, не вернули или не отметили выданным.
SMS-номера, которые уже пришли или за которые вернули монетки, не показываем: у них
свой учёт, отметка о выдаче в заказе не ставится.
"""
import asyncio
import datetime as dt
import logging
from html import escape

from aiogram import F
from aiogram.types import CallbackQuery, InlineKeyboardButton as Button, InlineKeyboardMarkup

from config import ADMIN_ID, bot, dp
from db import get_pool

DAY = "unfulfilled_day"
MSK = dt.timezone(dt.timedelta(hours=3))
HOURS = range(10, 22)
LIMIT = 15

WHERE = """FROM fk_orders o
    LEFT JOIN giftapi_orders g ON g.fk_order_id=o.order_id
    LEFT JOIN sms_orders s ON s.order_id=o.order_id
    WHERE o.status='paid' AND o.fulfilled_at IS NULL
      AND o.paid_at < (now() AT TIME ZONE 'utc')-interval '1 hour'
      AND o.paid_at > (now() AT TIME ZONE 'utc')-interval '60 days'
      AND COALESCE(g.status,'') NOT IN ('completed','refunded')
      AND COALESCE(s.status,'') NOT IN ('done','refunded')"""
ROWS = f"""SELECT o.num,o.fk_intid,o.user_id,o.amount_rub,o.coins_spent,o.pack,o.paid_at,g.status gst,
      (g.fk_order_id IS NOT NULL) gift, COALESCE(g.fields_json->>'username','') recipient, count(*) OVER () total {WHERE} ORDER BY o.paid_at DESC LIMIT {LIMIT}"""
# День занимаем одним запросом: при двух работающих копиях бота придёт одно сообщение.
CLAIM = """INSERT INTO settings(key,value) VALUES ($1,$2) ON CONFLICT (key) DO UPDATE SET value=$2
    WHERE settings.value IS DISTINCT FROM $2 RETURNING 1"""

_STATUS = {"supplier_refunded": "поставщик отказал и вернул деньги", "failed": "выдача не прошла",
           "needs_review": "нужна проверка", "partially_completed": "выдан частично"}


def _what(row) -> str:
    kind, *rest = (row["pack"] or "").split(":")
    names = {"premium": "Telegram Premium", "stars": "Telegram Stars", "steam": "Steam", "esim": "eSIM", "vps": "VPS"}
    if kind == "gft" and rest:
        tail = {"premium": " мес.", "stars": " шт.", "steam": " ₽"}.get(rest[0])
        return names.get(rest[0], rest[0]) + (f" · {rest[1]}{tail}" if tail and len(rest) > 1 else "")
    if kind == "sms":
        return "SMS-номер · " + " · ".join(rest)
    if kind == "shop" and rest:
        return " · ".join([rest[0], *rest[2:]])
    return row["pack"] or "заказ"


def build(rows, who) -> tuple:
    total = rows[0]["total"]
    lines = [f"📋 <b>Оплачены, но не выполнены: {total}</b>"]
    for r in rows:
        paid = " + ".join(filter(None, (f"{r['amount_rub']} ₽" if r["amount_rub"] else "",
                                        f"{r['coins_spent']} монет" if r["coins_spent"] else ""))) or "0 ₽"
        date = r["paid_at"].replace(tzinfo=dt.timezone.utc).astimezone(MSK)
        lines.append(f"<b>#{r['num']}</b> · {escape(_what(r))} · {paid}\n"
                     + (f"Номер Kassa {r['fk_intid']}\n" if r["fk_intid"] else "") + f"Покупатель {who[r['user_id']]}"
                     + (f"\nПолучатель @{escape(r['recipient'].lstrip('@'))}" if r["recipient"] else "") + f"\n{date:%d.%m %H:%M} МСК\n"
                     + _STATUS.get(r["gst"], "нет отметки о выдаче"))
    if total > len(rows):
        lines.append(f"Показаны последние {len(rows)}.")
    kb = []
    if any(r["gift"] for r in rows):
        lines.append("Premium, Stars, Steam, eSIM и VPS: вернуть монетками или закрыть можно по кнопке «Проблемные заказы».")
        kb.append([Button(text="Проблемные заказы", callback_data="adm_gft:problems")])
    done = [Button(text=f"✅ #{r['num']} выдан", callback_data=f"unf:ok:{r['num']}") for r in rows if not r["gift"] and r["num"]]
    if done:
        lines.append("Если выдали заказ сами, отметьте его, и он уйдёт из списка. Клиенту сообщение не придёт.")
        kb += [done[i:i + 2] for i in range(0, len(done), 2)]
    return "\n\n".join(lines), InlineKeyboardMarkup(inline_keyboard=kb)


async def _screen(pool):
    from common import _who_user
    rows = await pool.fetch(ROWS)
    if not rows:
        return None
    return build(rows, {u: await _who_user(u) for u in {r["user_id"] for r in rows}})


async def run_once(pool, now=None) -> bool:
    now = now or dt.datetime.now(MSK)
    if now.hour not in HOURS or not await pool.fetchval(CLAIM, DAY, f"{now:%Y-%m-%d}"):
        return False
    try:
        screen = await _screen(pool)
        if screen:
            await bot.send_message(ADMIN_ID, screen[0], reply_markup=screen[1], parse_mode="HTML")
        return bool(screen)
    except Exception:
        await pool.execute("UPDATE settings SET value='' WHERE key=$1", DAY)   # повторим через 10 минут
        raise


async def unfulfilled_loop():
    await asyncio.sleep(120)
    while True:
        try:
            await run_once(await get_pool())
        except Exception:
            logging.exception("unfulfilled_loop")
        await asyncio.sleep(600)


@dp.callback_query(F.data.startswith("unf:ok:"))
async def mark_done(cb: CallbackQuery):
    if cb.from_user.id != ADMIN_ID:
        return await cb.answer()
    pool, num = await get_pool(), cb.data.rsplit(":", 1)[1]
    # Подарки, eSIM и VPS так не закрываем: у них свой статус и своё сообщение клиенту.
    done = num.isdigit() and await pool.fetchval(
        "UPDATE fk_orders o SET fulfilled_at=NOW() WHERE num=$1 AND status='paid' AND fulfilled_at IS NULL "
        "AND NOT EXISTS (SELECT 1 FROM giftapi_orders g WHERE g.fk_order_id=o.order_id) RETURNING 1", int(num))
    await cb.answer(f"Заказ #{num} отмечен выданным." if done else "Заказ уже закрыт.")
    screen = await _screen(pool)
    try:
        if screen:
            await cb.message.edit_text(screen[0], reply_markup=screen[1], parse_mode="HTML")
        else:
            await cb.message.edit_text("✅ Невыполненных оплаченных заказов нет.")
    except Exception as e:
        logging.info("unfulfilled edit: %s", type(e).__name__)
