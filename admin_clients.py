"""Админка: поиск клиента или заказа, карты клиента и действия с заказами поставщика."""
import logging

from aiohttp import web

import gift_cards as cards
import gift_orders
from config import ADMIN_ID
from db import get_pool, log_event

ACTIONS = {
    "retry": "Повторить выдачу",
    "check": "Сверить с поставщиком",
    "resend": "Отправить клиенту заказ ещё раз",
    "recode": "Обновить код у поставщика",
    "refund": "Вернуть монетами",
    "close": "Закрыть вручную",
}
STATUS = {
    "pending": "ждёт оплату", "paid": "оплачен, ждёт закупки", "processing": "покупаем у поставщика",
    "completed": "выдан", "failed": "ошибка закупки", "needs_review": "нужна проверка",
    "partially_completed": "выдан частично", "supplier_refunded": "поставщик вернул деньги",
    "refunded": "возвращено монетами",
}
STEP = {
    "code": "код выдан", "s1": "активирует код", "s2": "выбирает карту", "s3": "заполняет анкету",
    "s4": "получает карту", "t1": "активирует код", "t2": "пополняет карту", "t3": "проверяет баланс",
    "use": "готово, пользуется", "p1": "оплачивает сервис", "p2": "оплачивает сервис",
}


def actions(row):
    """Какие действия сейчас безопасны. Сервер проверяет их ещё раз перед выполнением."""
    status, product = row["status"], row["product"]
    if status in gift_orders.PROBLEM_STATUSES:
        if product in gift_orders.vps.PRODUCTS:
            return ["check"]
        return (["retry"] if status in ("failed", "needs_review") else []) + ["refund", "close"]
    if product != cards.PRODUCT:
        return []
    if status == "processing" and row["giftapi_uuid"]:
        return ["check"]
    if status == "completed" and row["card_status"] == "active":
        return ["resend"] + ([] if row["activated_at"] or not row["giftapi_uuid"] else ["recode"])
    return []


GIFT_SQL = (
    "SELECT g.*,c.id AS card_id,c.status AS card_status,c.step,c.activated_at,c.issued_at,"
    "c.voucher_encrypted IS NOT NULL AS has_code,g.fields_json->>'kind' AS kind "
    "FROM giftapi_orders g LEFT JOIN payment_cards c ON c.order_id=g.fk_order_id AND c.uid=g.user_id ")


def _iso(value):
    return value.isoformat() if value else ""


async def gift_info(conn, oid):
    """Данные поставщика для карточки заказа. Код ваучера сюда не попадает."""
    row = await conn.fetchrow(GIFT_SQL + "WHERE g.fk_order_id=$1", oid)
    if not row:
        return None
    info = {
        "supplier": gift_orders._supplier(oid), "uuid": row["giftapi_uuid"] or "",
        "status": STATUS.get(row["status"], row["status"]), "error": row["error_msg"] or "",
        "costUsd": str(row["cost_usd"]) if row["cost_usd"] is not None else "",
        "created": _iso(row["created_at"]), "completed": _iso(row["completed_at"]),
        "actions": [{"id": a, "label": ACTIONS[a]} for a in actions(row)],
    }
    if row["product"] == cards.PRODUCT:
        info["card"] = {
            "kind": cards.KINDS.get(row["kind"] or "issue", ""), "amount": row["quantity"],
            "step": STEP.get(row["step"], "код ещё не выдан"), "consent": _iso(row["card_consent_at"]),
            "activated": _iso(row["activated_at"]), "issued": _iso(row["issued_at"]),
        }
    return info


async def client_cards(conn, uid):
    """Выпуски, пополнения и подписки клиента для его карточки."""
    rows = await conn.fetch(
        "SELECT g.fk_order_id,g.quantity,g.price_rub,g.status,g.created_at,g.fields_json->>'kind' AS kind,"
        "f.num,f.fk_intid,f.status AS paid,c.step FROM giftapi_orders g "
        "JOIN fk_orders f ON f.order_id=g.fk_order_id AND f.user_id=g.user_id "
        "LEFT JOIN payment_cards c ON c.order_id=g.fk_order_id AND c.uid=g.user_id "
        "WHERE g.user_id=$1 AND g.product='payment_card' ORDER BY g.id DESC LIMIT 100", uid)
    if not rows:
        return None
    subs = await conn.fetch("SELECT service_key,price_usd,renewal_at,remind FROM card_subscriptions "
                            "WHERE uid=$1 ORDER BY renewal_at LIMIT 50", uid)
    paid = [r for r in rows if r["paid"] == "paid" and r["status"] != "refunded"]
    return {
        "issued": sum((r["kind"] or "issue") == "issue" for r in paid),
        "topups": sum(r["kind"] == "topup" for r in paid),
        "rub": sum(r["price_rub"] for r in paid), "usd": sum(r["quantity"] for r in paid),
        "orders": [{
            "id": r["fk_order_id"], "num": r["num"], "fk": r["fk_intid"] or "",
            "kind": cards.KINDS.get(r["kind"] or "issue", ""), "amount": r["quantity"], "rub": r["price_rub"],
            "status": STATUS.get(r["status"], r["status"]), "step": STEP.get(r["step"], ""),
            "created": _iso(r["created_at"])} for r in rows],
        "subs": [{"service": r["service_key"], "price": str(r["price_usd"]),
                  "date": r["renewal_at"].strftime("%d.%m.%Y"), "remind": r["remind"]} for r in subs],
    }


async def recode(oid):
    """Заново берёт у поставщика уже купленный код. Новой покупки нет."""
    pool = await get_pool()
    row = await pool.fetchrow(GIFT_SQL + "WHERE g.fk_order_id=$1", oid)
    if not row or "recode" not in actions(row):
        return "Код обновить нельзя: заказ не выдан или код уже активирован."
    try:
        order = await gift_orders._get_order(oid, row["giftapi_uuid"])
        if order.get("external_id") != oid or order.get("status") != "completed":
            return "Поставщик не подтвердил этот заказ. Код не изменён."
        code = cards.delivery(order.get("items"), row["sku_id"])
        if not code:
            return "Поставщик не вернул код. Прежний код не изменён."
        secret = cards.cipher().encrypt(code.encode())
    except Exception as exc:
        logging.warning("Card recode %s: %s", oid, type(exc).__name__)
        return "Поставщик не ответил. Код не изменён, попробуй через минуту."
    changed = await pool.fetchval(
        "UPDATE payment_cards SET voucher_encrypted=$2,updated_at=NOW() WHERE order_id=$1 AND status='active' "
        "AND activated_at IS NULL RETURNING id", oid, secret)
    return "Код обновлён. Клиент увидит его в разделе карты." if changed else "Клиент уже активировал код."


async def act(oid, action):
    pool = await get_pool()
    row = await pool.fetchrow(GIFT_SQL + "WHERE g.fk_order_id=$1", oid)
    if not row:
        return False, "Заказ не найден."
    if action not in actions(row):
        return False, "Статус заказа изменился. Открой заказ заново."
    await log_event(row["user_id"], "admin_gift", f"{ACTIONS[action]} · {oid}")
    if action == "recode":
        return True, await recode(oid)
    if action == "resend":
        sent = await gift_orders.client_card(row, "✅ Оплата прошла", "Доставлено ✅")
        return bool(sent), "Отправлено клиенту." if sent else "Не отправилось: клиент мог закрыть бота."
    if action == "check" and row["product"] == cards.PRODUCT:
        await gift_orders.reconcile(oid, row["giftapi_uuid"])
        return True, "Статус сверен."
    return True, await gift_orders.owner_action(oid, "retry" if action == "check" else action)


def _like(text):
    return "%" + text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


async def search(conn, query):
    """Клиенты и номера заказов по нику, имени, ID, № заказа, FreeKassa или поставщика."""
    q = str(query or "").replace("\x00", "").strip().lstrip("#@").strip()[:80]
    if not q or (len(q) < 2 and not q.isdigit()):
        return [], []
    # Кусок номера ищем с 6 знаков, иначе короткие числа совпадали бы почти со всеми заказами.
    orders = await conn.fetch(
        "SELECT f.order_id,f.user_id FROM fk_orders f LEFT JOIN giftapi_orders g ON g.fk_order_id=f.order_id "
        "WHERE f.num::text=$1 OR f.fk_intid::text=$1 OR lower(f.order_id)=lower($1) OR lower(g.giftapi_uuid)=lower($1) "
        "OR ($3 AND (f.order_id ILIKE $2 OR g.giftapi_uuid ILIKE $2)) "
        "ORDER BY COALESCE(f.paid_at,f.created_at) DESC LIMIT 20", q, _like(q), len(q) >= 6)
    users = await conn.fetch(
        "SELECT u.user_id,COALESCE(u.username,'') AS username,COALESCE(u.full_name,'') AS full_name,"
        "(SELECT COUNT(*) FROM fk_orders f WHERE f.user_id=u.user_id AND f.status='paid') AS paid "
        "FROM users u WHERE u.user_id::text=$1 OR u.username ILIKE $2 OR u.full_name ILIKE $2 "
        "OR u.user_id=ANY($3::bigint[]) "
        "ORDER BY (u.user_id::text=$1 OR lower(u.username)=lower($1)) DESC NULLS LAST,paid DESC LIMIT 20",
        q, _like(q), list({r["user_id"] for r in orders if r["user_id"]}))
    return users, [r["order_id"] for r in orders]


async def _body(request):
    from common import _admin_uid_from_body
    try:
        body = await request.json()
    except Exception:
        body = {}
    uid = _admin_uid_from_body(body) if isinstance(body, dict) else None
    if not uid or uid != ADMIN_ID:
        return None
    return body


async def api_search(request):
    from common import _adm_items_for_orders, _adm_nick, _fin_cfg, _fin_db_offset
    body = await _body(request)
    if body is None:
        return web.json_response({"ok": False}, status=403)
    try:
        async with (await get_pool()).acquire() as conn:
            users, ids = await search(conn, body.get("q"))
            items = await _adm_items_for_orders(conn, ids, await _fin_db_offset(conn), await _fin_cfg(conn))
        for item in items.values():
            item.pop("_ts", None)
        return web.json_response({
            "ok": True, "orders": [items[i] for i in ids if i in items],
            "users": [{"id": u["user_id"], "user": _adm_nick(u["username"], u["full_name"], u["user_id"]),
                       "name": _adm_nick("", u["full_name"], u["user_id"]), "paid": u["paid"]} for u in users]})
    except Exception as exc:
        logging.error("Admin search: %s", type(exc).__name__)
        return web.json_response({"ok": False}, status=500)


async def api_action(request):
    body = await _body(request)
    if body is None:
        return web.json_response({"ok": False}, status=403)
    try:
        ok, msg = await act(str(body.get("id") or ""), str(body.get("action") or ""))
        return web.json_response({"ok": ok, "msg": msg})
    except ValueError as exc:
        return web.json_response({"ok": False, "msg": str(exc)})
    except Exception as exc:
        logging.error("Admin gift action: %s", type(exc).__name__)
        return web.json_response({"ok": False, "msg": "Не удалось. Открой заказ заново и проверь статус."})


def register(app):
    app.router.add_post("/api/admin/client-search", api_search)
    app.router.add_post("/api/admin/gift-order-action", api_action)
