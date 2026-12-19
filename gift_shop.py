"""Shared checkout and settings for the Telegram and WebApp storefronts."""
import asyncio
import json
import logging
import re
import secrets
from decimal import Decimal
from uuid import UUID

from aiohttp import web
from db import get_pool, get_setting, deduct_coins
from giftapi import PRESETS, GiftError, client, quantity, resolve_offer, username
from ns_gifts import calc_price_rub

SETTINGS = {
    "rate": ("nsgifts_usd_rate", "100"),
    "markup": ("giftapi_markup", "12"),
    "stars": ("giftapi_markup:stars", ""),
    "premium": ("giftapi_markup:premium", ""),
    "threshold": ("giftapi_balance_threshold", "20"),
    "starsOn": ("giftapi:enabled:stars", "0"),
    "premiumOn": ("giftapi:enabled:premium", "0"),
}


async def enabled(product):
    return product in PRESETS and await get_setting("giftapi:enabled:" + product, "0") == "1"


async def sync_menu():
    """Показывает или прячет кнопки Stars/Premium в главном меню по флагам из админки."""
    from keyboards import set_gift_buttons
    set_gift_buttons(await enabled("stars"), await enabled("premium"))


async def settings():
    return {k: await get_setting(*pair) for k, pair in SETTINGS.items()}


def validate(key, value):
    if key.endswith("On"):
        if type(value) is not bool:
            raise ValueError("Выбери режим выдачи.")
        return str(int(value))
    raw = str(value).strip().replace(",", ".")
    if key in PRESETS and raw == "":
        return ""
    if not re.fullmatch(r"[0-9]{1,9}(?:\.[0-9]{1,6})?", raw):
        raise ValueError("Введи неотрицательное число.")
    if key == "rate" and not 50 <= Decimal(raw) <= 500:
        raise ValueError("Введи курс от 50 до 500 ₽.")
    if key not in ("rate", "threshold") and Decimal(raw) > 100:
        raise ValueError("Введи наценку от 0 до 100 %.")
    return raw


async def save_settings(body):
    changes = [(pair[0], validate(k, body[k])) for k, pair in SETTINGS.items() if k in body]
    if not changes:
        raise ValueError("Выбери настройку.")
    if not client.ready and any(k.startswith("giftapi:enabled:") and v == "1" for k, v in changes):
        raise ValueError("Сначала задай GIFTAPI_TOKEN и GIFTAPI_SECRET.")
    async with (await get_pool()).acquire() as conn, conn.transaction():
        await conn.executemany("INSERT INTO settings(key,value) VALUES($1,$2) "
                               "ON CONFLICT(key) DO UPDATE SET value=excluded.value", changes)
    from common import _INJECT_CACHE
    _INJECT_CACHE.clear()
    try:
        await sync_menu()
    except Exception as e:
        logging.warning("GiftAPI menu sync: %s", type(e).__name__)


async def diagnostics(action):
    if action == "catalog":
        groups = {}
        for item in await client.products():
            group = (item.get("category") or {}).get("name") or item.get("type") or "Другие"
            groups.setdefault(group, []).append(item["name"])
        return "\n\n".join(f"{k}\n" + "\n".join(sorted(v)) for k, v in sorted(groups.items()))
    partner = await client.me() if action == "check" else None
    b = await client.balance()
    return ((f"{partner['name']} · " + ("активен" if partner["is_active"] else "отключён") + "\n")
            if partner else "") + f"Баланс {b['balance']} {b['currency']} · доступно {b['available_balance']}"


def quote_cost(q, fields):
    if q.get("currency") != "USD" or not q.get("quote_id"):
        raise GiftError()
    if q.get("quantity", 1) != fields.get("quantity", 1):
        raise GiftError()
    if fields.get("amount") is not None and q.get("amount") != fields["amount"]:
        raise GiftError()
    usd = Decimal(str(q["total_amount"]))
    if not usd.is_finite() or usd <= 0:
        raise GiftError()
    return usd


async def offers(product, recipient="", count=None, *, exact=False):
    if not await enabled(product):
        raise ValueError("Услуга выключена. Открой магазин заново.")
    cfg = await settings()
    rate = float(validate("rate", cfg["rate"]))
    markup = float(validate("markup", cfg[product] or cfg["markup"]))
    products, prices = await asyncio.gather(client.products(), client.pricelist())
    index = {p["sku_id"]: p for p in prices}
    result = {}
    for n in ([count] if count is not None else PRESETS[product]):
        try:
            sku, fields, usd = resolve_offer(products, index, product, n, recipient)
            if exact:
                usd = quote_cost(await client.quote(sku, fields), fields)
            result[n] = (calc_price_rub(float(usd), rate, markup), sku, fields, usd)
        except GiftError:
            if count is not None:
                raise
    if not result:
        raise GiftError()
    return result


async def _existing_checkout(db, uid, checkout_id, recover=False):
    row = await db.fetchrow(
        "SELECT g.fk_order_id, g.checkout_url, g.price_rub, f.amount_rub, f.status, f.payment_method "
        "FROM giftapi_orders g JOIN fk_orders f ON f.order_id=g.fk_order_id "
        "WHERE g.user_id=$1 AND g.checkout_id=$2", uid, checkout_id)
    if not row:
        return None
    oid, rest = row["fk_order_id"], int(row["amount_rub"])
    if row["status"] not in ("pending", "paid"):
        return {"ok": False, "orderId": oid, "error": "closed", "msg": "Счёт закрыт. Обнови заказ."}
    status, url = row["status"], row["checkout_url"]
    if recover and status == "pending":
        # The first request may have died after the debit commit (worker restart).
        # Finish it without debiting again: fk_mark_paid / the URL write are idempotent.
        if not rest:
            await recover_coin_order(oid, uid, row["price_rub"])
            status = await db.fetchval("SELECT status FROM fk_orders WHERE order_id=$1", oid)
        elif not url:
            url = await _payment_link(oid, uid, rest, row["payment_method"])
    paid = status == "paid"
    return {"ok": True, "orderId": oid, "url": url, "paidByCoins": not rest and paid,
            "paid": paid, "price": row["price_rub"], "rest": rest,
            "coinsUsed": row["price_rub"] - rest,
            **({} if paid or rest else {"msg": "Проверяем оплату монетками. Не плати повторно."})}


async def _payment_link(oid, uid, rest, method):
    from common import fk_create_order
    from config import fk_pay_url
    url = (await fk_create_order(float(rest), oid, uid, payment_id=36)
           if method == "card" else fk_pay_url(rest, oid))
    if not url:
        raise ValueError("Ссылку создать не удалось. Попробуй ещё раз чуть позже.")
    await (await get_pool()).execute(
        "UPDATE giftapi_orders SET checkout_url=$2 WHERE fk_order_id=$1 AND checkout_url IS NULL", oid, url)
    return url


async def recover_coin_order(oid, uid, price):
    """Delivers a coin-only order left pending after its debit. Safe to repeat."""
    from common import deliver_coin_order
    return await deliver_coin_order(oid, uid, price)


async def recover_stuck_checkouts(pool):
    """Background: coin-only gift orders that stayed pending after the debit commit."""
    rows = await pool.fetch(
        "SELECT g.fk_order_id, g.user_id, g.price_rub FROM giftapi_orders g "
        "JOIN fk_orders f ON f.order_id=g.fk_order_id WHERE g.status='pending' "
        "AND COALESCE(f.status,'pending')='pending' AND f.amount_rub=0 AND COALESCE(f.coins_spent,0)>0 "
        "AND f.created_at < NOW()-INTERVAL '2 minutes' AND f.created_at > NOW()-INTERVAL '20 hours' "
        "ORDER BY f.created_at LIMIT 20")
    for r in rows:
        try:
            await recover_coin_order(r["fk_order_id"], r["user_id"], r["price_rub"])
        except Exception as e:
            logging.warning("GiftAPI recover %s: %s", r["fk_order_id"], type(e).__name__)


class _BalanceChanged(Exception):
    """Roll back the checkout reservation along with any debit."""


async def checkout(uid, body):
    from common import deliver_coin_order, _web_pay_rollback
    product = body.get("product")
    recipient = username(body.get("username"))
    n = quantity(product, body.get("quantity"))
    method = body.get("method")
    if method not in ("coins", "sbp", "card"):
        raise ValueError("Выбери способ оплаты.")
    try:
        checkout_id = UUID(str(body.get("checkout_id")))
    except ValueError:
        raise ValueError("Подтверждение устарело. Открой заказ заново.") from None
    pool = await get_pool()
    existing = await _existing_checkout(pool, uid, checkout_id, recover=True)
    if existing:
        return existing
    price, sku, fields, usd = (await offers(product, recipient, n, exact=True))[n]
    if body.get("expPrice") != price:
        return {"ok": False, "error": "stale", "price": price,
                "msg": f"Цена обновилась до {price} ₽. Проверь сумму и подтверди ещё раз."}
    use_coins = body.get("useCoins") is True or method == "coins"
    coins = body.get("expCoins", 0)
    oid = "gft_" + secrets.token_hex(12)
    snapshot = json.dumps({"username": recipient, "fields": fields})
    try:
        async with pool.acquire() as conn, conn.transaction():
            # A concurrent insert waits for the winner to commit before returning no row.
            reserved = await conn.fetchval(
                "INSERT INTO giftapi_orders(user_id,fk_order_id,external_id,product,sku_id,fields_json,"
                "quantity,price_usd,price_rub,checkout_id) VALUES ($1,$2,$2,$3,$4,$5,$6,$7,$8,$9) "
                "ON CONFLICT (user_id,checkout_id) DO NOTHING RETURNING id",
                uid, oid, product, sku, snapshot, n, usd, price, checkout_id)
            if not reserved:
                return await _existing_checkout(conn, uid, checkout_id)
            balance = 0
            if use_coins:
                balance = int(await conn.fetchval(
                    "SELECT coins FROM users WHERE user_id=$1 FOR UPDATE", uid) or 0)
            if (type(coins) is not int or coins != min(price, max(0, balance))
                    or use_coins != (coins > 0) or (method == "coins") != (coins == price)):
                raise _BalanceChanged
            rest = price - coins
            if coins and not await deduct_coins(uid, coins, reason=f"оплата заказа {oid}", conn=conn):
                raise _BalanceChanged
            await conn.execute(
                "INSERT INTO fk_orders(order_id,user_id,credits,amount_rub,pack,coins_spent,payment_method) "
                "VALUES ($1,$2,0,$3,$4,$5,$6)", oid, uid, rest, f"gft:{product}:{n}", coins, method)
    except _BalanceChanged:
        return {"ok": False, "error": "price_changed", "price": price, "balance": balance,
                "msg": "Баланс изменился. Проверь сумму монеток и подтверди ещё раз."}
    url = None
    if rest:
        try:
            url = await _payment_link(oid, uid, rest, method)
        except Exception:
            await _web_pay_rollback(oid, uid, coins)
            raise ValueError("Ссылку создать не удалось. Попробуй ещё раз или выбери другой способ.")
    elif not await deliver_coin_order(oid, uid, price):
        raise ValueError("Проверяем оплату. Не плати повторно, проверь «Мои покупки».")
    return {"ok": True, "orderId": oid, "url": url, "paidByCoins": not rest,
            "price": price, "rest": rest, "coinsUsed": coins}


async def tg_api(request):
    from common import _verify_tg_init_data, _web_access_denied
    try:
        body = await request.json()
        if not isinstance(body, dict):
            raise ValueError("Открой магазин заново.")
        uid = _verify_tg_init_data(body.get("initData") or "")
        if not uid:
            return web.json_response({"ok": False, "error": "auth"}, status=403)
        denied, msg = await _web_access_denied(uid)
        if denied:
            return web.json_response({"ok": False, "error": denied, "msg": msg}, status=403)
        if request.path.endswith("/pay"):
            return web.json_response(await checkout(int(uid), body))
        product = str(body.get("product"))
        n = quantity(product, body["quantity"]) if "quantity" in body else None
        recipient = username(body["username"]) if body.get("username") else ""
        items = await offers(product, recipient, n, exact=bool(recipient and n))
        return web.json_response({"ok": True, "prices": {str(k): v[0] for k, v in items.items()}})
    except ValueError as e:
        return web.json_response({"ok": False, "msg": str(e)})
    except Exception as e:
        logging.warning("GiftAPI shop: %s", type(e).__name__)
        return web.json_response({"ok": False, "msg": "Не удалось получить цену. Попробуй чуть позже."})
