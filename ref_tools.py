# -*- coding: utf-8 -*-
"""Диагностика и ручная привязка рефералов (Александр 30.11.2026).

/ref_check <@ник | id>                — почему приглашение засчитано или нет
/ref_set <@ник | id друга> <@ник | id пригласившего>
                                       — вручную записать пригласившего;
                                         если друг уже платил — начислить бонус
"""
import html
import logging

from aiogram import F
from aiogram.filters import StateFilter
from aiogram.types import Message

from config import ADMIN_ID, bot, dp


def _e(x) -> str:
    return html.escape(str(x if x is not None else "—"))


async def _resolve(arg: str):
    """@ник или id → строка users (dict) или None."""
    from db import get_pool
    arg = (arg or "").strip()
    pool = await get_pool()
    async with pool.acquire() as c:
        if arg.lstrip("-").isdigit():
            r = await c.fetchrow("SELECT * FROM users WHERE user_id=$1", int(arg))
        else:
            r = await c.fetchrow("SELECT * FROM users WHERE LOWER(username)=LOWER($1) "
                                 "ORDER BY created_at DESC LIMIT 1", arg.lstrip("@"))
    return dict(r) if r else None


def _who(u) -> str:
    if not u:
        return "—"
    un = u.get("username") or ""
    return (f"@{_e(un)} " if un else f"{_e(u.get('full_name') or '')} ") + f"(<code>{u['user_id']}</code>)"


async def _paid_orders(uid: int):
    from db import get_pool
    pool = await get_pool()
    async with pool.acquire() as c:
        rows = await c.fetch(
            "SELECT order_id, amount_rub, COALESCE(coins_spent,0) AS coins, paid_at FROM fk_orders "
            "WHERE user_id=$1 AND status='paid' ORDER BY paid_at", uid)
    return [dict(r) for r in rows]


@dp.message(F.text.startswith("/ref_check"), StateFilter("*"))
async def ref_check(message: Message):
    if message.from_user.id != ADMIN_ID:
        return
    parts = (message.text or "").split()
    if len(parts) < 2:
        await message.answer("Формат: <code>/ref_check @ник</code> или <code>/ref_check 123456</code>",
                             parse_mode="HTML")
        return
    u = await _resolve(parts[1])
    if not u:
        await message.answer(
            f"❌ <b>{_e(parts[1])}</b> нет в базе бота.\n\n"
            "Значит, этот человек ни разу не нажимал «Старт» в боте (и не писал ему). "
            "Пока он не откроет бота по реф-ссылке, засчитать приглашение нечему. "
            "Если он оплачивал через мини-приложение, не запуская бота, — попроси его "
            "открыть ссылку пригласившего и нажать «Старт», затем используй /ref_set.",
            parse_mode="HTML")
        return
    ref = None
    if u.get("referred_by"):
        ref = await _resolve(str(u["referred_by"]))
    partner = None
    if u.get("partner_id"):
        partner = await _resolve(str(u["partner_id"]))
    orders = await _paid_orders(u["user_id"])
    fmt = lambda d: d.strftime("%d.%m.%Y %H:%M") if d else "—"
    lines = [
        f"🔎 <b>Реферал: {_who(u)}</b>\n",
        f"📅 Попал в базу: {fmt(u.get('created_at'))}",
        f"▶️ Первый «Старт»: {fmt(u.get('started_at'))}",
        f"🤝 Пригласил: {_who(ref) if ref else '<b>никто не записан</b>'}",
    ]
    if partner:
        lines.append(f"🏢 Закреплён за партнёром: {_who(partner)}")
    lines.append(f"💳 Оплат: <b>{len(orders)}</b>"
                 + (f" · первая {fmt(orders[0]['paid_at'])} на {orders[0]['amount_rub']}₽" if orders else ""))
    lines.append(f"🎁 Бонус пригласившему выплачен: {'да' if u.get('ref_bonus_paid') else 'нет'}")
    # Вывод
    if partner:
        verdict = ("Клиент партнёра (B2B): он не попадает в обычную рефералку — партнёр "
                   "получает долю с наценки, а не бонус за друга.")
    elif ref:
        verdict = ("Приглашение записано. " + (
            "Бонус выплачен." if u.get("ref_bonus_paid") else
            ("Оплаты есть, но бонус не выплачен — проверь: у пригласившего премиум-рефералка "
             "(тогда идёт % с каждой оплаты) или он заблокирован." if orders else
             "Бонус придёт пригласившему после первой оплаты.")))
    else:
        verdict = ("Пригласивший не записан. Обычно это значит, что человек открыл бота "
                   "раньше, чем перешёл по реф-ссылке (повторный «Старт» уже не засчитывается), "
                   "или зашёл не по ссылке. Привязать вручную: "
                   f"<code>/ref_set {u['user_id']} ID_пригласившего</code>")
    lines.append(f"\n💡 {verdict}")
    if ref:
        try:
            from db import get_ref_premium
            rp = await get_ref_premium(ref["user_id"]) or {}
            if rp.get("ref_premium"):
                lines.append("⭐ У пригласившего включена премиум-рефералка: разовый бонус не "
                             "начисляется, вместо него % монетками с каждой оплаты.")
        except Exception:
            pass
        if ref.get("partner"):
            lines.append("🏢 Пригласивший — партнёр.")
    await message.answer("\n".join(lines), parse_mode="HTML")


@dp.message(F.text.startswith("/ref_set"), StateFilter("*"))
async def ref_set(message: Message):
    if message.from_user.id != ADMIN_ID:
        return
    parts = (message.text or "").split()
    if len(parts) < 3:
        await message.answer("Формат: <code>/ref_set @друг @пригласивший</code> (можно ID)",
                             parse_mode="HTML")
        return
    u = await _resolve(parts[1])
    r = await _resolve(parts[2])
    if not u or not r:
        await message.answer("❌ Кого-то из них нет в базе бота (не нажимал «Старт»).")
        return
    if u["user_id"] == r["user_id"]:
        await message.answer("❌ Нельзя пригласить самого себя.")
        return
    if u.get("referred_by") and u["referred_by"] != r["user_id"]:
        await message.answer(f"⚠️ У {_who(u)} уже записан другой пригласивший: "
                             f"<code>{u['referred_by']}</code>. Не меняю.", parse_mode="HTML")
        return
    from db import get_pool
    pool = await get_pool()
    async with pool.acquire() as c:
        await c.execute("UPDATE users SET referred_by=$2 WHERE user_id=$1 AND referred_by IS NULL",
                        u["user_id"], r["user_id"])
    orders = await _paid_orders(u["user_id"])
    out = [f"✅ {_who(u)} записан как друг {_who(r)}."]
    try:
        await bot.send_message(
            r["user_id"],
            "🎉 <b>Тебе засчитан новый реферал!</b>\n\nДруг, которого ты пригласил, "
            "теперь в твоей реферальной программе."
            + ("" if orders else " Бонус придёт после его первой покупки."),
            parse_mode="HTML")
    except Exception:
        pass
    if orders and not u.get("ref_bonus_paid"):
        try:
            from common import process_referral_bonus
            await process_referral_bonus(u["user_id"], order_amount=float(orders[0]["amount_rub"] or 0))
            out.append(f"💰 Он уже платил ({orders[0]['amount_rub']}₽) — бонус за первую покупку начислен.")
        except Exception as e:
            logging.error(f"ref_set bonus {u['user_id']}: {e}")
            out.append(f"⚠️ Бонус не начислился: {_e(str(e)[:150])}")
    await message.answer("\n".join(out), parse_mode="HTML")
