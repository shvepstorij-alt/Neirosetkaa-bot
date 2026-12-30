# -*- coding: utf-8 -*-
"""Закрепление приглашённых (24.12.2026).

Каждый переход по ссылке ?start=ref_<id> пишется в ref_touches вместе с итогом,
поэтому потерянных молча приглашений больше нет: спорные видны в админке
(«Клиенты → Закрепить друга»), и закрепить их можно одним нажатием.

Правила автозакрепления по ссылке:
  • у человека ещё нет пригласившего и он не клиент B2B-партнёра;
  • он ни разу ничего не покупал;
  • он впервые открыл бота либо появился в нём не раньше чем WINDOW_DAYS дней назад.
Ручное закрепление владельцем (attach_manual) срок и покупки не ограничивает:
начисляет обеим сторонам то, что они получили бы, перейди друг по ссылке сразу.
"""
import asyncio
import html
import logging
from datetime import datetime

from config import (ADMIN_ID, COINS_REF_PERCENT, COINS_REF_REPEAT_PERCENT, FREE_CREDITS,
                    REF_WELCOME_CREDITS, _ref_bonus_for_count, bot)
from db import add_coins, add_credits_batch, get_pool, get_setting, set_setting

WINDOW_DAYS = 30
# 5 % с повторных покупок действуют с этой даты — раньше их никто не получал.
REPEAT_SINCE = datetime(2026, 12, 9)

SCHEMA = """CREATE TABLE IF NOT EXISTS ref_touches (
    referrer_id BIGINT NOT NULL,
    friend_id   BIGINT NOT NULL,
    result      TEXT NOT NULL,
    hits        INTEGER NOT NULL DEFAULT 1,
    hidden      BOOLEAN NOT NULL DEFAULT FALSE,
    first_at    TIMESTAMPTZ DEFAULT NOW(),
    last_at     TIMESTAMPTZ DEFAULT NOW(),
    PRIMARY KEY (friend_id, referrer_id)
)"""
# Отказы, накопленные до журнала: раньше о них помнил только флаг в settings.
BACKFILL = """INSERT INTO ref_touches (referrer_id, friend_id, result, first_at, last_at)
    SELECT split_part(key,':',2)::bigint, split_part(key,':',3)::bigint, 'before', NULL, NULL
    FROM settings WHERE key ~ '^ref_notcounted:[0-9]+:[0-9]+$'
    ON CONFLICT DO NOTHING"""

RESULTS = {
    "attached": "закреплён",
    "same": "уже был закреплён за этим же другом",
    "other": "уже закреплён за другим",
    "bought": "покупал до перехода по ссылке",
    "old": f"в боте больше {WINDOW_DAYS} дней",
    "partner": "клиент партнёра",
    "partner_old": "ссылка партнёра, но человек уже был в боте",
    "mutual": "сам пригласил этого человека",
    "unknown": "в ссылке несуществующий пригласивший",
    "blocked": "пригласивший заблокирован",
    "maintenance": "перешёл во время техработ",
    "before": "не засчитан до обновления",
}

# Реальная оплата заказа: доплата монетками из суммы вычитается, как в «Деньгах»,
# а заказ каталога за Stars идёт по цене каталога, как и при обычном начислении.
_PAID_SQL = """SELECT * FROM (
    SELECT f.order_id, COALESCE(f.paid_at, f.created_at) AS at,
           CASE WHEN f.pack LIKE 'nsg:%' AND COALESCE(f.coins_spent,0)>0 AND n.price_rub IS NOT NULL
                THEN LEAST(f.amount_rub, GREATEST(0, n.price_rub - f.coins_spent))
                ELSE COALESCE(f.amount_rub,0) END AS rub
    FROM fk_orders f LEFT JOIN nsgifts_orders n ON n.fk_order_id=f.order_id
    WHERE f.user_id=$1 AND f.status='paid') o
    WHERE rub > 0 ORDER BY at, order_id"""


class RefError(Exception):
    """Закрепить нельзя; текст показывается владельцу."""


async def init(conn) -> None:
    await conn.execute(SCHEMA)
    await conn.execute(BACKFILL)


async def touch(referrer_id: int, friend_id: int, result: str) -> None:
    """Журнал не должен мешать /start, поэтому сбой только логируем."""
    try:
        pool = await get_pool()
        async with pool.acquire() as c:
            # Повторный «Старт» не затирает итог «закреплён».
            await c.execute(
                "INSERT INTO ref_touches AS t (referrer_id, friend_id, result) VALUES ($1,$2,$3) "
                "ON CONFLICT (friend_id, referrer_id) DO UPDATE SET hits=t.hits+1, last_at=NOW(), "
                "first_at=COALESCE(t.first_at, NOW()), "
                "result=CASE WHEN EXCLUDED.result='same' AND t.result='attached' THEN t.result "
                "ELSE EXCLUDED.result END", referrer_id, friend_id, result)
    except Exception as e:
        logging.error(f"ref touch {referrer_id}->{friend_id} {result}: {e}")


async def pending_referrer(friend_id: int) -> int | None:
    """Чья ссылка была открыта во время техработ (тогда /start не обрабатывался)."""
    try:
        pool = await get_pool()
        async with pool.acquire() as c:
            return await c.fetchval(
                "SELECT referrer_id FROM ref_touches WHERE friend_id=$1 AND result='maintenance' "
                f"AND last_at > NOW() - INTERVAL '{WINDOW_DAYS} days' ORDER BY last_at LIMIT 1", friend_id)
    except Exception as e:
        logging.error(f"ref pending {friend_id}: {e}")
        return None


async def _give_welcome(conn, friend_id: int) -> int:
    """Приветственные кредиты человек уже получил — доначисляем разницу до реферальных."""
    diff = max(0, int(REF_WELCOME_CREDITS) - int(FREE_CREDITS))
    if diff:
        await add_credits_batch(friend_id, diff, source="referral", days_valid=30, conn=conn)
    return diff


async def attach_by_link(friend_id: int, referrer_id: int) -> tuple[str, int]:
    """Закрепляет уже известного боту человека. Возвращает (итог, кредиты другу)."""
    pool = await get_pool()
    async with pool.acquire() as c, c.transaction():
        # Обе строки под замком: два человека могут открыть ссылки друг друга разом.
        rows = {r["user_id"]: r for r in await c.fetch(
            "SELECT user_id, referred_by, partner_id, ref_bonus_paid, "
            f"  started_at IS NULL OR created_at > NOW() - INTERVAL '{WINDOW_DAYS} days' AS fresh "
            "FROM users WHERE user_id = ANY($1::bigint[]) ORDER BY user_id FOR UPDATE",
            [friend_id, referrer_id])}
        u, ref = rows.get(friend_id), rows.get(referrer_id)
        if not u:
            return "old", 0
        if not ref:
            return "unknown", 0
        if ref["referred_by"] == friend_id:
            return "mutual", 0
        if u["referred_by"]:
            return ("same" if u["referred_by"] == referrer_id else "other"), 0
        if u["partner_id"]:
            return "partner", 0
        if u["ref_bonus_paid"] or await c.fetchval(
                "SELECT EXISTS(SELECT 1 FROM fk_orders WHERE user_id=$1 "
                "  AND (status='paid' OR (status='refunded' AND paid_at IS NOT NULL))) "
                "OR EXISTS(SELECT 1 FROM payments WHERE user_id=$1) "
                "OR EXISTS(SELECT 1 FROM payments_fk WHERE user_id=$1) "
                "OR EXISTS(SELECT 1 FROM stars_payments WHERE user_id=$1)", friend_id):
            return "bought", 0
        if not u["fresh"]:
            return "old", 0
        await c.execute("UPDATE users SET referred_by=$2 WHERE user_id=$1", friend_id, referrer_id)
        return "attached", await _give_welcome(c, friend_id)


async def find_user(arg) -> dict | None:
    """@ник, ник или id → строка users."""
    arg = str(arg or "").strip().lstrip("@")
    if not arg:
        return None
    pool = await get_pool()
    async with pool.acquire() as c:
        if arg.isascii() and arg.isdigit():
            r = await c.fetchrow("SELECT * FROM users WHERE user_id=$1", int(arg)) if len(arg) < 19 else None
        else:
            r = await c.fetchrow("SELECT * FROM users WHERE LOWER(username)=LOWER($1) "
                                 "ORDER BY last_active DESC NULLS LAST LIMIT 1", arg)
    return dict(r) if r else None


async def attach_manual(friend_id: int, referrer_id: int, apply: bool = False) -> dict:
    """Ручное закрепление. apply=False — только посчитать, что будет начислено.

    Связь, отметка о первой покупке и все начисления — одна транзакция: либо
    получили обе стороны, либо не изменилось ничего. Повторный вызов отобьётся
    на проверке referred_by, повторное начисление по заказу — на UNIQUE(order_id).
    """
    if friend_id == referrer_id:
        raise RefError("Нельзя пригласить самого себя.")
    pool = await get_pool()
    async with pool.acquire() as c, c.transaction():
        rows = {r["user_id"]: r for r in await c.fetch(
            "SELECT * FROM users WHERE user_id = ANY($1::bigint[]) ORDER BY user_id FOR UPDATE",
            [friend_id, referrer_id])}
        u, r = rows.get(friend_id), rows.get(referrer_id)
        if not u:
            raise RefError("Друга нет в базе: он ещё не открывал бота.")
        if not r:
            raise RefError("Пригласившего нет в базе: он ещё не открывал бота.")
        if u["referred_by"] == referrer_id:
            raise RefError("Он уже закреплён за этим пригласившим.")
        if u["referred_by"]:
            raise RefError(f"Он уже закреплён за другим (ID {u['referred_by']}), бонусы ушли туда.")
        if u["partner_id"]:
            raise RefError("Это клиент B2B-партнёра: партнёр получает долю с наценки, а не бонусы.")
        if r["partner"]:
            raise RefError("Пригласивший — B2B-партнёр, реферальные бонусы ему не положены.")
        if r["referred_by"] == friend_id:
            raise RefError("Наоборот: этот друг сам пригласил того, кого вы указали.")
        if r["is_blocked"]:
            raise RefError("Пригласивший заблокирован, бонусы ему не начисляются.")

        orders = [(o["order_id"], round(float(o["rub"]), 2), o["at"]) for o in await c.fetch(_PAID_SQL, friend_id)]
        premium = bool(r["ref_premium"])
        first = bool(orders) and not premium and not u["ref_bonus_paid"]
        credits = 0
        lines = []                                    # (заказ, сумма, монетки)
        if premium:
            pct, left = await _premium_terms(c, r)
            for oid, rub, _ in orders:
                coins = round(rub * pct / 100, 2)
                if left is not None:
                    coins = round(min(coins, left), 2)
                    left -= coins
                if coins > 0:
                    lines.append((oid, rub, coins))
        else:
            if first:
                credits = _ref_bonus_for_count(int(await c.fetchval(
                    "SELECT COUNT(*) FROM users WHERE referred_by=$1 AND ref_bonus_paid", referrer_id) or 0))
                oid, rub, _ = orders[0]
                lines.append((oid, rub, round(rub * COINS_REF_PERCENT, 2)))
            for oid, rub, at in orders[1 if first else 0:]:
                if at and at >= REPEAT_SINCE:
                    lines.append((oid, rub, round(rub * COINS_REF_REPEAT_PERCENT, 2)))

        welcome = max(0, int(REF_WELCOME_CREDITS) - int(FREE_CREDITS))
        coins_total = round(sum(x[2] for x in lines), 2)
        if apply:
            await c.execute("UPDATE users SET referred_by=$2, ref_bonus_paid=ref_bonus_paid OR $3 WHERE user_id=$1",
                            friend_id, referrer_id, first)
            welcome = await _give_welcome(c, friend_id)
            if credits:
                await add_credits_batch(referrer_id, credits, source="referral", days_valid=30, conn=c)
            # Первую покупку тоже пишем в журнал: если вебхук по ней ещё
            # выполняется, 5 % сверху по тому же заказу он уже не начислит.
            log = "ref_premium_log" if premium else "ref_repeat_log"
            coins_total = 0.0
            for oid, rub, coins in lines:
                if await c.fetchval(
                        f"INSERT INTO {log} (referrer_id, referee_id, order_id, amount_rub, coins) "
                        "VALUES ($1,$2,$3,$4,$5) ON CONFLICT (order_id) DO NOTHING RETURNING id",
                        referrer_id, friend_id, oid, rub, coins):
                    coins_total = round(coins_total + coins, 2)
            if coins_total > 0:
                await add_coins(referrer_id, coins_total, reason=f"ref_manual uid={friend_id}", conn=c)
            await c.execute(
                "INSERT INTO ref_touches (referrer_id, friend_id, result, hits) VALUES ($1,$2,'attached',0) "
                "ON CONFLICT (friend_id, referrer_id) DO UPDATE SET result='attached'", referrer_id, friend_id)
        return dict(friend=dict(u), referrer=dict(r), orders=len(orders),
                    spent=round(sum(o[1] for o in orders), 2), premium=premium,
                    friend_credits=welcome, ref_credits=credits, ref_coins=coins_total)


async def _premium_terms(c, r) -> tuple[float, float | None]:
    """Процент премиум-реферера и остаток месячного лимита (None — без лимита)."""
    async def num(key, default):
        try:
            return float(await c.fetchval("SELECT value FROM settings WHERE key=$1", key) or default)
        except ValueError:
            return float(default)
    pct = r["ref_premium_pct"] if r["ref_premium_pct"] is not None else await num("ref_premium_pct", 10)
    cap = await num("ref_premium_cap", 0)
    if cap <= 0:
        return max(0.0, float(pct)), None
    used = float(await c.fetchval(
        "SELECT COALESCE(SUM(coins),0) FROM ref_premium_log "
        "WHERE referrer_id=$1 AND created_at >= date_trunc('month', NOW())", r["user_id"]) or 0)
    return max(0.0, float(pct)), max(0.0, cap - used)


async def _send(uid: int, text: str) -> bool:
    try:
        await bot.send_message(uid, text, parse_mode="HTML")
        return True
    except Exception as e:
        logging.info(f"ref notify {uid}: {e}")
        return False


async def notify_manual(p: dict) -> dict:
    """Сообщения обеим сторонам после ручного закрепления."""
    got = []
    if p["ref_credits"]:
        got.append(f"✨ Кредиты: <b>+{p['ref_credits']}</b>")
    if p["ref_coins"]:
        got.append(f"🪙 Монетки: <b>+{p['ref_coins']:.0f} ₽</b>")
    ref_ok = await _send(p["referrer"]["user_id"],
        "🎉 <b>Тебе засчитан приглашённый друг!</b>\n\n"
        + ("Он уже покупал в боте, поэтому бонус начислен сразу:\n" + "\n".join(got) if got
           else "Бонус придёт после его следующей покупки." if p["orders"]
           else "Бонус придёт после его первой покупки."))
    friend_ok = await _send(p["friend"]["user_id"],
        "🤝 <b>Приглашение от друга засчитано!</b>\n\n"
        f"✨ Тебе начислено <b>+{p['friend_credits']} кредитов</b>.") if p["friend_credits"] else False
    return dict(ref=ref_ok, friend=friend_ok)


# ── Сторож ───────────────────────────────────────────────────────────────────
# Друг закреплён и платил рублями больше 15 минут назад, а бонус не отмечен.
_UNPAID = """SELECT DISTINCT u.user_id, u.referred_by, u.username AS un, u.full_name AS fn,
      r.username AS run, r.full_name AS rfn FROM users u
    JOIN users r ON r.user_id=u.referred_by AND NOT COALESCE(r.ref_premium,FALSE)
    JOIN fk_orders f ON f.user_id=u.user_id AND f.status='paid' AND f.amount_rub>0
      AND f.paid_at < (now() AT TIME ZONE 'utc') - INTERVAL '15 minutes'
      AND NOT (f.pack LIKE 'nsg:%' AND COALESCE(f.coins_spent,0)>=f.amount_rub)
    WHERE NOT u.ref_bonus_paid
      AND NOT EXISTS (SELECT 1 FROM settings s WHERE s.key='ref_unpaid_alert:'||u.user_id)
    ORDER BY 1 LIMIT 20"""
_REFUSED = """SELECT t.friend_id, t.referrer_id, t.result, extract(epoch FROM t.last_at) AS at,
      u.username AS un, u.full_name AS fn, r.username AS run, r.full_name AS rfn FROM ref_touches t
    JOIN users u ON u.user_id=t.friend_id AND u.referred_by IS NULL AND u.partner_id IS NULL
    LEFT JOIN users r ON r.user_id=t.referrer_id
    WHERE NOT t.hidden AND t.result IN ('bought','old','maintenance')
      AND t.last_at > to_timestamp($1::float8)
    ORDER BY t.last_at DESC"""
_REFUSED_SHOWN = 15          # чтобы сообщение не превысило предел Telegram


def _who(username, full_name, uid) -> str:
    """«@ник (ID)»; без ника имя, без имени только ID. ID копируется нажатием."""
    name = "@" + username if username else (full_name or "").strip()[:40]
    return (html.escape(name) + " " if name else "") + f"(<code>{uid}</code>)"


async def watch_once() -> None:
    """Пишет владельцу о невыплаченных бонусах и новых незасчитанных переходах."""
    since = float(await get_setting("ref_watch_since", "0") or 0)
    pool = await get_pool()
    async with pool.acquire() as c:
        unpaid = await c.fetch(_UNPAID)
        refused = await c.fetch(_REFUSED, since)
    lines = [f"💸 Бонус не начислен: друг {_who(r['un'], r['fn'], r['user_id'])}, "
             f"пригласил {_who(r['run'], r['rfn'], r['referred_by'])}" for r in unpaid]
    if refused:
        lines.append(f"🔗 Незасчитанных переходов по ссылкам: <b>{len(refused)}</b>")
        lines += [f"• {_who(r['un'], r['fn'], r['friend_id'])}, пригласил "
                  f"{_who(r['run'], r['rfn'], r['referrer_id'])}: {RESULTS.get(r['result'], r['result'])}"
                  for r in refused[:_REFUSED_SHOWN]]
        if len(refused) > _REFUSED_SHOWN:
            lines.append(f"… и ещё {len(refused) - _REFUSED_SHOWN}")
        lines.append("Проверить: /admin → «Клиенты» → «Закрепить друга»")
    if not lines or not await _send(ADMIN_ID, "👥 <b>Рефералка: нужна проверка</b>\n\n" + "\n".join(lines)):
        return
    for r in unpaid:
        await set_setting(f"ref_unpaid_alert:{r['user_id']}", "1")
    if refused:
        # +0,001 с: float округляет микросекунды, и последняя запись нашлась бы снова.
        await set_setting("ref_watch_since", str(float(refused[0]["at"]) + 0.001))


async def watch_loop() -> None:
    while True:
        await asyncio.sleep(3600)
        try:
            await watch_once()
        except Exception as e:
            logging.error(f"ref watch: {e}", exc_info=True)


# ── Админка ──────────────────────────────────────────────────────────────────
async def _body(request):
    from aiohttp import web
    from common import _admin_uid_from_body
    try:
        body = await request.json()
    except Exception:
        body = {}
    if not isinstance(body, dict) or _admin_uid_from_body(body) != ADMIN_ID:
        return None, web.json_response({"ok": False}, status=403)
    return body, None


async def api_attach(request):
    """{friend, ref, apply} — @ник или ID. Без apply возвращает расчёт бонусов."""
    from aiohttp import web
    from common import _adm_nick
    body, denied = await _body(request)
    if denied is not None:            # пустой web.Response в булевом виде — False
        return denied
    try:
        friend, ref = await find_user(body.get("friend")), await find_user(body.get("ref"))
        if not friend or not ref:
            who = "Друга" if not friend else "Пригласившего"
            return web.json_response({"ok": False, "msg": f"{who} нет в базе. Проверьте ID или @ник: "
                                                          "человек должен хотя бы раз открыть бота."})
        apply = body.get("apply") is True
        p = await attach_manual(friend["user_id"], ref["user_id"], apply)
        out = {"ok": True, "applied": apply}
        if apply:
            out["notified"] = await notify_manual(p)
        for k in ("friend", "referrer"):
            x = p[k]
            out[k] = {"id": x["user_id"], "user": _adm_nick(x.get("username") or "", x.get("full_name") or "",
                                                           x["user_id"])}
        out.update({k: p[k] for k in ("orders", "spent", "premium", "friend_credits", "ref_credits", "ref_coins")})
        return web.json_response(out)
    except RefError as e:
        return web.json_response({"ok": False, "msg": str(e)})
    except Exception as e:
        logging.error(f"api_ref_attach: {e}", exc_info=True)
        return web.json_response({"ok": False, "msg": "Сбой сервера. Ничего не начислено, если друг "
                                                      "не появился в карточке как закреплённый."}, status=500)


async def api_touches(request):
    """Переходы по ссылкам, где друг так и остался ни за кем не закреплён."""
    from aiohttp import web
    from common import _adm_nick
    body, denied = await _body(request)
    if denied is not None:            # пустой web.Response в булевом виде — False
        return denied
    try:
        pool = await get_pool()
        async with pool.acquire() as c:
            if body.get("hide"):
                await c.execute("UPDATE ref_touches SET hidden=TRUE WHERE friend_id=$1 AND referrer_id=$2",
                                int(body["hide"]), int(body["ref"]))
            rows = await c.fetch(
                "SELECT t.*, extract(epoch FROM t.last_at)::bigint AS ts, "
                "  u.username AS un, u.full_name AS fn, r.username AS run, r.full_name AS rfn, "
                "  (SELECT COUNT(*) FROM fk_orders f WHERE f.user_id=t.friend_id AND f.status='paid') AS paid "
                "FROM ref_touches t JOIN users u ON u.user_id=t.friend_id "
                "JOIN users r ON r.user_id=t.referrer_id "
                "WHERE NOT t.hidden AND u.referred_by IS NULL AND u.partner_id IS NULL "
                "  AND NOT COALESCE(r.partner,FALSE) AND COALESCE(r.is_blocked,0)=0 "
                "  AND r.referred_by IS DISTINCT FROM t.friend_id "
                "ORDER BY t.last_at DESC NULLS LAST, u.created_at DESC LIMIT 100")
        return web.json_response({"ok": True, "rows": [dict(
            friend={"id": r["friend_id"], "user": _adm_nick(r["un"] or "", r["fn"] or "", r["friend_id"])},
            ref={"id": r["referrer_id"], "user": _adm_nick(r["run"] or "", r["rfn"] or "", r["referrer_id"])},
            why=RESULTS.get(r["result"], r["result"]), ts=r["ts"], paid=r["paid"]) for r in rows]})
    except Exception as e:
        logging.error(f"api_ref_touches: {e}", exc_info=True)
        return web.json_response({"ok": False}, status=500)


def register(app) -> None:
    app.router.add_post("/api/admin/ref-attach", api_attach)
    app.router.add_post("/api/admin/ref-touches", api_touches)
