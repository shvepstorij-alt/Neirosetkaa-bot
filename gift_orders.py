"""GiftAPI delivery. Only the paid -> processing winner can submit an order."""
import asyncio
import datetime
import hmac
import json
import logging
import time
from decimal import Decimal
from html import escape
from urllib.parse import quote
from uuid import UUID

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from aiohttp import web
from config import ADMIN_ID, PERSONAL_USERNAME, bot
from db import add_coins, fk_get_order, get_pool, get_user
from giftapi import GiftError, client, signature
import gift_shop
import gift_cards as cards
import gift_esim as esim
import gift_vps as vps
import ns_topup
from gift_shop import quote_cost

PROBLEM_STATUSES = ("failed", "partially_completed", "supplier_refunded", "needs_review")
# Schedule before the request so a timeout or worker restart cannot block the queue.
RETRY_SQL = ("attempts=attempts+1, next_retry_at=NOW()+"
             "INTERVAL '1 minute' * (1 << LEAST(attempts,6))")


def _supplier(oid):
    return "NS Gifts" if ns_topup.owns(oid) else "GiftAPI"


async def _get_order(oid, uuid):
    return await (ns_topup.get_order(oid, uuid) if ns_topup.owns(oid) else client.get_order(uuid))


async def _list_orders(oid):
    return await (ns_topup if ns_topup.owns(oid) else client).list_orders(oid)


def label(pack, name=""):
    _, product, n = pack.split(":")
    if product == cards.PRODUCT:
        kind = (json.loads(name).get("kind") or "issue") if name and name.startswith("{") else "issue"
        return f"💳 {cards.KINDS[kind]} · ${n}"
    if product == "vps_addon":
        addon = json.loads(name).get("addon") if name and name.startswith("{") else None
        return "🖥 VPS · " + vps.ADDONS.get(addon, "Дополнительные услуги")
    if product in vps.PRODUCTS:
        return ("🖥 VPS · аренда" if product == "vps" else "🖥 VPS · продление") + f" · {n} мес."
    if product in esim.PRODUCTS:
        text = "🌍 eSIM" if product == "esim" else "🌍 eSIM · докупка"
        if name and name.startswith("{"):
            d = json.loads(name)
            volume = "Безлимит" if d["unlimited"] else f"{d['gb']:g} ГБ"
            days = d["days"]
            unit = ("дней" if 11 <= days % 100 <= 14 else "день" if days % 10 == 1
                    else "дня" if days % 10 in (2, 3, 4) else "дней")
            text += f" · {d['dest_name']} · {volume} / {days} {unit}"
        return text
    if product == "steam":
        text = f"🎮 Steam · пополнение на {n} ₽"
        if name and name.startswith("{"):
            details = json.loads(name)
            text += f" ({gift_shop.steam_estimate(details)})"
            name = details["account"]
        return text + (f" · логин {name}" if name else "")
    title = f"⭐ {n} Telegram Stars" if product == "stars" else f"💎 Telegram Premium {n} мес."
    return title + (f" для @{name}" if name else "")


def stage(status):
    return {
        "completed": ("done", "Доставлено", "done"),
        "processing": ("delivering", "Отправляем", "wait"),
        "failed": ("delivering", "Оформляем вручную", "act"),
        "needs_review": ("delivering", "Оформляем вручную", "act"),
        "partially_completed": ("delivering", "Оформляем вручную", "act"),
        "supplier_refunded": ("delivering", "Не выполнен, решаем вопрос", "act"),
        "refunded": ("refunded", "Монетки возвращены", "off"),
    }.get(status, ("paid", "Оплачен", "wait"))


def title(row):
    recipient = row["fields_json"]
    if row["product"] not in ("steam", cards.PRODUCT, *esim.PRODUCTS, *vps.PRODUCTS):
        recipient = json.loads(recipient)["username"]
    return label(f"gft:{row['product']}:{row['quantity']}", recipient)


async def notify(uid, text, **kwargs):
    try:
        # HTML нужен, чтобы premium_emoji подставил свои значки. Сам текст без разметки.
        await bot.send_message(uid, escape(text, quote=False), parse_mode="HTML", **kwargs)
        return True
    except Exception as e:
        logging.warning("GiftAPI notification %s: %s", uid, type(e).__name__)
        return False


_PAY = {"sbp": "СБП", "card": "карта", "coins": "монетки", "stars": "Telegram Stars"}
_MSK = datetime.timezone(datetime.timedelta(hours=3))


def paid_line(order):
    """«3150 ₽ · СБП · оплачен 30.12.2026 20:22 МСК» по строке fk_orders."""
    parts = [f"{order['amount_rub']} ₽"] if order.get("amount_rub") else []
    if order.get("coins_spent"):
        parts.append(f"{order['coins_spent']} монеток")
    if order.get("amount_rub") and order.get("payment_method"):
        parts.append(_PAY.get(order["payment_method"], str(order["payment_method"])))
    if order.get("paid_at"):
        at = order["paid_at"]
        at = at if at.tzinfo else at.replace(tzinfo=datetime.timezone.utc)
        parts.append(f"оплачен {at.astimezone(_MSK):%d.%m.%Y %H:%M} МСК")
    return " · ".join(parts)


def recipient(fields):
    """Кому выдаём: «@ник» для Premium и Stars, логин для Steam. Пусто — товар без получателя."""
    try:
        data = json.loads(fields) if isinstance(fields, str) else fields or {}
        if data.get("username"):
            return "@" + str(data["username"]).lstrip("@")
        return f"логин Steam {data['account']}" if data.get("account") else ""
    except Exception:
        return ""


async def buyer(uid):
    """«@ник» покупателя, без ника — имя, в крайнем случае ID."""
    try:
        user = await get_user(int(uid)) or {}
        return "@" + user["username"] if user.get("username") else user.get("full_name") or f"ID {uid}"
    except Exception:
        return f"ID {uid}"


async def order_info(oid, uid=None):
    """Всё о заказе для сообщений владельцу: номер, FreeKassa, покупатель, оплата, внутренний код.
    База не ответила — остаются код и ID покупателя: предупреждение важнее подробностей."""
    lines = []
    try:
        order = await fk_get_order(oid) or {}
        uid = uid or order.get("user_id")
        if order.get("num"):
            lines.append(f"🧾 Заказ #{order['num']}" + (f" · Номер Kassa {order['fk_intid']}" if order.get("fk_intid") else ""))
        user = await get_user(int(uid)) if uid else None
        name = "@" + user["username"] if (user or {}).get("username") else (user or {}).get("full_name") or ""
        lines.append(f"👤 Покупатель {name} ({uid})" if name else f"👤 Покупатель {uid}")
        to = recipient(await (await get_pool()).fetchval(
            "SELECT fields_json FROM giftapi_orders WHERE fk_order_id=$1 AND product IN ('premium','stars','steam')", oid))
        if to:
            lines.append(f"🎁 Получатель {to}")
        if paid_line(order):
            lines.append(f"💳 {paid_line(order)}")
    except Exception as e:
        logging.warning("order info %s: %s", oid, type(e).__name__)
        if uid and not any("Покупатель" in x for x in lines):
            lines.append(f"👤 Покупатель {uid}")
    return "\n".join([*lines, f"🆔 {oid}"])


async def admin_card(row):
    oid = row["fk_order_id"]
    actions = [("Вернуть монетами", "refund"), ("Закрыть вручную", "close")]
    if row["product"] in vps.PRODUCTS:
        actions = [("Сверить с Astra VPS", "retry")]
    elif row["status"] in ("failed", "needs_review"):
        actions.insert(0, ("Повторить", "retry"))
    buttons = [[InlineKeyboardButton(text=text, callback_data=f"adm_gft:{action}:{oid}")]
               for text, action in actions]
    reason = row["error_msg"] or "Проверь выдачу"
    if row["status"] == "supplier_refunded":
        refund = json.loads(row["refund_json"] or "{}")
        amount = f" · {refund['amount']} $" if refund.get("amount") else ""
        reason = f"Возврат поставщика{amount}. Клиенту ещё не вернули средства."
        if row["error_msg"]:
            reason += f"\nОтвет поставщика: {row['error_msg']}"
        if row["product"] == "premium":
            reason += "\nЧаще всего так бывает, если у получателя ещё действует прежний Premium."
    item = title(row)
    if row["product"] == cards.PRODUCT:
        step = await (await get_pool()).fetchval(
            "SELECT step FROM payment_cards WHERE uid=$1 AND order_id=$2", row["user_id"], oid)
        item += f"\nСтатус {row['status']} · шаг {step or 'ожидание'}"
    if row["product"] == "steam":
        details = json.loads(row["fields_json"], parse_float=Decimal)
        item += f"\nНоминал: {details['amount']} USD · валюта кошелька: {details['currency']}"
    if row["product"] in esim.PRODUCTS:
        for sim in await esim.admin_list(await get_pool(), oid):
            item += f"\nICCID {sim['iccid']} · {sim['status']}"
    sent = await notify(ADMIN_ID, f"⚠️ {_supplier(oid)} · заказ не выполнен\n{item} · {row['price_rub']} ₽\n\n"
                        f"{await order_info(oid, row['user_id'])}"
                        + (f"\nНомер у поставщика: {row['giftapi_uuid']}" if row.get("giftapi_uuid") else "")
                        + f"\n\n{reason}",
                        reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons))
    if sent:
        await (await get_pool()).execute(
            "UPDATE giftapi_orders SET admin_notified_at=NOW() WHERE fk_order_id=$1 AND status=$2 "
            "AND admin_notified_at IS NULL", oid, row["status"])
    return sent


async def client_card(row, head, status, footer="", *, contact=False):
    """Сообщение клиенту с полной информацией о заказе. → True, если доставлено."""
    if row["product"] == cards.PRODUCT:
        try:
            from handlers_cards import order_card
            return await order_card(bot, row, head, status)
        except Exception as exc:
            logging.warning("GiftAPI card: %s", type(exc).__name__)
            return False
    if row["product"] in vps.PRODUCTS:
        try:
            from handlers_vps import order_card
            return await order_card(row, head, status, footer)
        except Exception as exc:
            logging.warning("VPS card: %s", type(exc).__name__)
            return False
    if row["product"] in esim.PRODUCTS:
        try:
            from handlers_esim import order_card
            return await order_card(bot, row, head, status, footer)
        except Exception as exc:
            logging.warning("GiftAPI eSIM card: %s", type(exc).__name__)
            return False
    oid = row["fk_order_id"]
    try:
        from common import _order_ref_line
        ref = await _order_ref_line(oid)
    except Exception:
        ref = f"🧾 Заказ {oid}"
    try:
        paid = paid_line(await fk_get_order(oid) or {})
    except Exception:
        paid = ""
    try:
        name = json.loads(row["fields_json"]).get("username") or ""
    except Exception:
        name = ""
    what = (f"⭐ {row['quantity']} Telegram Stars" if row["product"] == "stars"
            else f"💎 Telegram Premium · {row['quantity']} мес.")
    amount = f"💳 Оплата: {paid}\n" if paid else f"💳 Сумма: {row['price_rub']} ₽\n"
    if row["product"] == "steam":
        details = json.loads(row["fields_json"])
        line = gift_shop.steam_line(row["quantity"], row["price_rub"], details["amount"],
                                    details.get("rate_note"), currency=details["currency"],
                                    estimate=gift_shop.steam_estimate(details))
        what = f"{line}\nЛогин Steam · {details['account']}\n{gift_shop.STEAM_NOTE}"
        amount = ""
    text = (f"{head}\n\n{ref}\n{what}\n"
            + f"👤 Покупатель: {await buyer(row['user_id'])}\n"
            + (f"🎁 Получатель: @{name}\n" if name else "")
            + f"{amount}📍 Статус: {status}"
            + (f"\n\n{footer}" if footer else ""))
    buttons = [[InlineKeyboardButton(text="📦 Мои покупки", callback_data="profile_history")]]
    if contact:
        hello = f"Здравствуйте! Не выполнен {ref.removeprefix('🧾 ').replace('Заказ', 'заказ')}. Прикладываю скриншот."
        buttons.insert(0, [InlineKeyboardButton(
            text="💬 Написать Александру", url=f"https://t.me/{PERSONAL_USERNAME}?text={quote(hello)}")])
    return await notify(row["user_id"], text, reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons))


# Поставщик не называет причину, только «top-up failed». Клиенту показываем, что бывает чаще всего.
_FAIL_REASONS = {
    "premium": ("у получателя ещё действует прежняя подписка Premium",
                "@username указан с ошибкой или его недавно сменили",
                "временный сбой на стороне поставщика"),
    "stars": ("@username указан с ошибкой или его недавно сменили",
              "временный сбой на стороне поставщика"),
    "steam": ("логин Steam указан с ошибкой: нужен логин для входа, а не ник",
              "валюта или регион аккаунта не подошли",
              "временный сбой на стороне поставщика"),
}


def problem_text(product):
    """Что сказать клиенту, когда поставщик отказал и вернул деньги. "" — у товара своё сообщение."""
    reasons = _FAIL_REASONS.get(product)
    if not reasons:
        return ""
    return ("Поставщик не смог выполнить заказ. Возможные причины:\n"
            + "\n".join(f"• {r}" for r in reasons)
            + f"\n\nНапишите Александру @{PERSONAL_USERNAME}: пришлите номер заказа и скриншот этого сообщения. "
              "Он оформит заказ заново или вернёт оплату. Повторно платить не нужно.")


async def paid_card(row):
    # Уведомление не должно мешать выдаче: любые сбои здесь только логируем.
    try:
        if row["product"] == cards.PRODUCT:
            return await client_card(row, "✅ Оплата получена", "Готовим код")
        if row["product"] in vps.PRODUCTS:
            if row["product"] == "vps_addon":
                return await client_card(row, "✅ Оплата получена", "Выполняем операцию VPS")
            return await client_card(row, "✅ Оплата получена", "Продлеваем VPS" if row["product"] == "vps_renew"
                                     else "Создаём VPS. Это может занять несколько минут.")
        if row["product"] in esim.PRODUCTS:
            return await client_card(row, "✅ Оплата получена", "Готовим eSIM" if row["product"] == "esim"
                                     else "Добавляем пакет трафика")
        if row["product"] == "steam":
            return await client_card(row, "✅ Оплата получена", "Пополняем кошелёк Steam",
                                     "Обычно деньги приходят за 1–5 минут. Мы сообщим о зачислении.")
        await client_card(row, "✅ Оплата получена", "Отправляем подарок",
                          "Обычно это занимает 1–2 минуты. Мы напишем сюда, как только всё будет готово.")
    except Exception as e:
        logging.warning("GiftAPI paid card: %s", type(e).__name__)


async def manual_card(row):
    await admin_card(row)
    if row["status"] != "supplier_refunded":
        await client_card(row, "⏳ Заказ задерживается", "Оформляем вручную",
                          "Автоматическая выдача не прошла, поэтому заказ оформит менеджер. "
                          "Деньги не потеряются, повторно платить не нужно. Мы напишем сюда, "
                          "когда всё будет готово.\n\n"
                          f"Если ждать неудобно, напишите @{PERSONAL_USERNAME}: пришлите номер заказа "
                          "и скриншот этого сообщения.", **({"contact": True} if row["product"] in _FAIL_REASONS else {}))
    elif problem_text(row["product"]):
        names = {"premium": "Premium не подключён", "stars": "Звёзды не отправлены", "steam": "Steam не пополнен"}
        await client_card(row, "⚠️ " + names[row["product"]], "Не выполнен, решаем вопрос",
                          problem_text(row["product"]), contact=True)


async def complete(row):
    oid = row["fk_order_id"]
    head = "🎉 Звёзды отправлены" if row["product"] == "stars" else "🎉 Telegram Premium подключён"
    footer = ("Звёзды уже на балансе получателя в Telegram." if row["product"] == "stars"
              else "Подписка активна на аккаунте получателя. Проверьте значок Premium в Telegram.")
    if row["product"] == cards.PRODUCT:
        head, footer = "✅ Оплата прошла", ""
    if row["product"] == "steam":
        head, footer = "🎉 Кошелёк Steam пополнен", "Проверь баланс кошелька в Steam."
    if row["product"] in esim.PRODUCTS:
        head = "🎉 eSIM готова" if row["product"] == "esim" else "🎉 Пакет добавлен"
        footer = "Открой «Мои eSIM» в Mini App."
    if row["product"] in vps.PRODUCTS:
        head, footer = "✅ VPS готов" if row["product"] == "vps" else "✅ VPS продлён", ""
    if row["product"] == "vps_addon":
        head = "✅ VPS · " + vps.ADDONS[json.loads(row["fields_json"])["addon"]] + " · готово"
    if await client_card(row, head, "Доставлено ✅", footer):
        await (await get_pool()).execute(
            "UPDATE giftapi_orders SET delivered_at=NOW() WHERE fk_order_id=$1", oid)
    elif row["product"] in vps.PRODUCTS:
        if not row.get("admin_notified_at") and await notify(
                ADMIN_ID, f"Astra VPS · заказ выполнен, клиент не получил уведомление.\n{title(row)}\n{await order_info(oid, row['user_id'])}"):
            await (await get_pool()).execute(
                "UPDATE giftapi_orders SET admin_notified_at=NOW() WHERE fk_order_id=$1", oid)
    else:
        await notify(ADMIN_ID, f"{_supplier(oid)} · заказ доставлен, клиент не получил уведомление.\n{title(row)}\n{await order_info(oid, row['user_id'])}")


async def fail(oid, reason, *, version, rejected=False, review=False):
    status = "status='needs_review'" if review else "status='failed'"
    rejection = "card_rejected=TRUE" if rejected else "card_rejected=FALSE"
    row = await (await get_pool()).fetchrow(
        f"UPDATE giftapi_orders SET {status},{rejection},error_msg=$2, updated_at=NOW(), "
        "admin_notified_at=NULL, attempts=0, next_retry_at=NOW()+INTERVAL '1 minute' "
        "WHERE fk_order_id=$1 AND status='processing' "
        "AND updated_at=$3 AND giftapi_uuid IS NULL RETURNING *",
        oid, reason, version)
    if row:
        await manual_card(row)


async def _deliver_esim(conn, row, items):
    sim = esim.delivery(items, row["sku_id"])
    if not sim:
        return None
    if row["product"] == "esim":
        if not all(isinstance(sim.get(k), str) and sim[k].strip()
                   for k in ("qr_code_text", "smdp_address", "matching_id")):
            return None
        return await esim.issue(conn, row, sim)
    if sim.get("status") != "recharged":
        return None
    sim_id = json.loads(row["fields_json"])["esim_id"]
    return await conn.fetchrow(
        "UPDATE giftapi_esims SET last_checked_at=NULL,status='updating' "
        "WHERE uid=$1 AND id=$2 AND iccid=$3 AND status<>'revoked' RETURNING *",
        row["user_id"], sim_id, str(sim["iccid"]))


async def apply_result(oid, order):
    # Neither webhook status nor webhook refund data is authoritative.
    if order.get("external_id") != oid or not order.get("id"):
        raise GiftError()
    uuid = order["id"]
    pool = await get_pool()
    await pool.execute("UPDATE giftapi_orders SET giftapi_uuid=$2 WHERE external_id=$1 "
                       "AND product NOT IN ('vps','vps_renew','vps_addon') AND giftapi_uuid IS NULL AND status IN ('processing','failed')", oid, uuid)
    refund = order.get("refund") or {}
    status = order.get("status")
    items = order.get("items") or []
    full_refund = refund.get("status") in ("full", "refunded") or (
        status == "refunded" and refund.get("status") != "partial")
    if full_refund or refund.get("status") == "partial" or refund.get("amount"):
        status = "supplier_refunded"
    elif status == "cancelled":
        status = "failed"
    elif status not in ("completed", "failed", "partially_completed"):
        # The supplier is still working on it: a local 'failed' (e.g. after an ambiguous
        # submission) must go back to tracking, and compensation must not be offered.
        revived = await pool.fetchrow(
            "UPDATE giftapi_orders SET status='processing', error_msg=NULL, admin_notified_at=NOW(), "
            "attempts=0, next_retry_at=NOW()+INTERVAL '5 minutes', updated_at=NOW() "
            "WHERE external_id=$1 AND giftapi_uuid=$2 AND status='failed' RETURNING *", oid, uuid)
        if revived:
            await notify(ADMIN_ID, f"🔄 {_supplier(oid)}\n{title(revived)}\n{await order_info(oid)}\n\nЗаказ найден у поставщика "
                         "и ещё выполняется. Кнопки возврата и закрытия больше не актуальны.")
        return
    # Не передаём выдачу ваучера даже в параметры SQL или текст ошибки.
    card_sku = await pool.fetchval(
        "SELECT sku_id FROM giftapi_orders WHERE external_id=$1 AND product='payment_card'", oid)
    if isinstance(card_sku, str):
        code = cards.delivery(items, card_sku) if status == "completed" else None
        items = {"issued": bool(code)}
        error = None
        try:
            amount = Decimal(str(refund.get("amount")))
            refund = {"amount": str(amount)} if amount.is_finite() and amount > 0 else {}
        except ArithmeticError:
            refund = {}
    else:
        error = next((i.get("error_message") for i in items if i.get("error_message")), None)
    if status in ("failed", "partially_completed"):
        error = error or ("Частичная выдача, проверь позиции" if status == "partially_completed"
                          else "Поставщик отклонил заказ")
    issued = None
    async with pool.acquire() as conn, conn.transaction():
        row = await conn.fetchrow(
            "UPDATE giftapi_orders SET status=$3,delivery_json=$4,refund_json=$5,error_msg=$6,"
            "admin_notified_at=NULL, attempts=0, next_retry_at=NOW()+INTERVAL '1 minute', "
            "updated_at=NOW(),completed_at=NOW() WHERE external_id=$1 AND giftapi_uuid=$2 "
            "AND (status='processing' OR (status IN ('failed','partially_completed') AND $3='completed') "
            "OR (status='needs_review' AND $3='completed' AND delivery_json IS DISTINCT FROM $4::jsonb) "
            "OR ($3='supplier_refunded' AND status IN ('completed','failed','partially_completed','needs_review') "
            "AND (refund_json IS NULL OR refund_json='{}'::jsonb))) RETURNING *",
            oid, uuid, status, json.dumps(items),
            json.dumps(refund or {"status": "refunded"}) if status == "supplier_refunded" else None, error)
        if full_refund:
            # Also revoke on a later full refund after a partial refund or compensation.
            await conn.execute(
                "UPDATE giftapi_esims e SET status='revoked',can_renew=FALSE FROM giftapi_orders g "
                "WHERE e.order_id=g.fk_order_id AND g.external_id=$1 AND g.giftapi_uuid=$2 "
                "AND e.status<>'revoked'", oid, uuid)
        if not row:
            return
        if row["product"] == cards.PRODUCT:
            if status == "supplier_refunded":
                await conn.execute("UPDATE payment_cards SET status='revoked',updated_at=NOW() WHERE order_id=$1", oid)
            elif status == "completed":
                await cards.issue(conn, row, order, code)
                if not code:
                    status = "needs_review"
                    row = await conn.fetchrow(
                        "UPDATE giftapi_orders SET status='needs_review',completed_at=NULL,error_msg=$2 "
                        "WHERE fk_order_id=$1 RETURNING *", oid,
                        "Не удалось распознать код ваучера. Проверь выдачу у поставщика.")
        if status == "completed":
            if row["product"] in esim.PRODUCTS:
                issued = await _deliver_esim(conn, row, items)
                if not issued:
                    status = "needs_review"
                    row = await conn.fetchrow(
                        "UPDATE giftapi_orders SET status='needs_review',completed_at=NULL,error_msg=$2 "
                        "WHERE fk_order_id=$1 RETURNING *", oid,
                        "GiftAPI завершил заказ без корректных данных eSIM. Проверь выдачу у поставщика.")
            if status == "completed":
                await conn.execute("UPDATE fk_orders SET fulfilled_at=NOW() WHERE order_id=$1", oid)
        elif status == "supplier_refunded":
            # A refund can arrive after an earlier completed webhook.
            await conn.execute("UPDATE fk_orders SET fulfilled_at=NULL WHERE order_id=$1 "
                               "AND fulfilled_at IS NOT NULL", oid)
    if status == "completed":
        if row["product"] == "esim_topup":
            await client.invalidate_esim_status(issued["iccid"])
        if issued and row["product"] == "esim" and not issued["universal_link"]:
            try:
                await esim.refresh(pool, issued)
            except Exception as exc:
                logging.warning("GiftAPI eSIM refresh %s: %s", oid, type(exc).__name__)
        await complete(row)
    else:
        await manual_card(row)
        if full_refund and row["product"] == "esim":
            await client_card(row, "eSIM отменена", "Оформляем возврат")
    return status


async def reconcile(oid, uuid=None):
    if not uuid:
        matches = await _list_orders(oid)
        uuid = next((x["id"] for x in matches if x.get("external_id") == oid), None)
        if not uuid:
            return False
    order = await _get_order(oid, uuid)
    if order.get("id") != uuid:
        raise GiftError()
    await apply_result(oid, order)
    return True


class CardLimit(Exception):
    pass


async def giftapi_fulfill_after_payment(order_id):
    pool = await get_pool()
    row = await pool.fetchrow(
        "UPDATE giftapi_orders g SET status='processing', updated_at=NOW(), error_msg=NULL, "
        "attempts=0, next_retry_at=NOW()+INTERVAL '5 minutes' "
        "FROM fk_orders f WHERE f.order_id=g.fk_order_id AND g.fk_order_id=$1 AND f.status='paid' "
        "AND g.status='paid' AND g.user_id=f.user_id RETURNING g.*, "
        "f.amount_rub + COALESCE(f.coins_spent,0) AS paid", order_id)
    if not row:
        return
    version = row["updated_at"]
    if row["paid"] != row["price_rub"]:
        return await fail(order_id, "Сумма с монетками не совпадает с ценой. Проверь оплату.", version=version)
    if not row["giftapi_uuid"]:
        await paid_card(row)
    if row.get("product") in vps.PRODUCTS:
        from vps_orders import advance
        await pool.execute("UPDATE giftapi_orders SET next_retry_at=NOW() WHERE fk_order_id=$1", order_id)
        try:
            return await advance(pool, order_id)
        except Exception as exc:
            # Background polling will resume the transaction. A database error
            # may include bound access data, so don't log the exception text.
            logging.warning("VPS order %s: %s", order_id, type(exc).__name__)
            return
    sku = row["sku_id"]
    submitted = False
    try:
        if row["giftapi_uuid"]:
            return await reconcile(order_id, row["giftapi_uuid"])
        details = json.loads(row["fields_json"])
        steam = row.get("product") == "steam"
        topup = row.get("product") == "esim_topup"
        if row.get("product") in esim.PRODUCTS:
            fields = {"quantity": 1}
            if topup:
                sim = await esim.renewable(pool, row["user_id"], details["esim_id"])
                if sim["dest"] != details["dest"]:
                    raise GiftError()
        else:
            fields = gift_shop.steam_fields(details) if steam else details["fields"]
        supplier = ns_topup if ns_topup.owns(order_id) else client
        q = await supplier.quote(sku, fields)
        if row.get("product") == cards.PRODUCT:
            cards.cipher()
            cost = cards.cost(q, fields)
        else:
            cost = quote_cost(q, fields, steam=steam, catalog_currency=details.get("denomination_currency"))
        is_card = row.get("product") == cards.PRODUCT
        if is_card:
            cfg = await gift_shop.settings()
            if cost * Decimal(cfg["rate"]) > row["price_rub"]:
                return await fail(order_id, "Себестоимость выше цены счёта.", version=version, review=True)
        elif cost > row["price_usd"] * Decimal("1.05"):
            return await fail(order_id, f"Закупка выросла с {row['price_usd']} до {cost} $ (>5 %).", version=version)
        # Fence stale executors (including an owner retry) and hold the row through POST.
        # A concurrent negative supplier lookup cannot fail this newer version.
        async with pool.acquire() as conn, conn.transaction():
            if is_card:
                # Общая блокировка на время проверки и резервирования дневной квоты.
                await conn.execute("SELECT pg_advisory_xact_lock(74219,1)")
                limited = await conn.fetchval(
                    "SELECT COUNT(*) >= $2 OR COUNT(*) FILTER(WHERE user_id=$1) >= $3 "
                    "FROM giftapi_orders WHERE product='payment_card' AND card_purchase_at>=CURRENT_DATE",
                    row["user_id"], int(cfg["cardTotal"]), int(cfg["cardDaily"]))
                if limited is True:
                    raise CardLimit
            claimed = await conn.fetchval(
                "UPDATE giftapi_orders SET cost_usd=$2,updated_at=clock_timestamp(), "
                "card_purchase_at=CASE WHEN product='payment_card' THEN NOW() END, "
                "next_retry_at=NOW()+INTERVAL '5 minutes' WHERE fk_order_id=$1 "
                "AND status='processing' AND giftapi_uuid IS NULL "
                "AND (product<>'payment_card' OR cost_usd IS NULL) "
                "AND EXISTS (SELECT 1 FROM fk_orders WHERE order_id=$1 AND status='paid') "
                "AND (product<>'esim_topup' OR EXISTS (SELECT 1 FROM giftapi_esims e "
                "WHERE e.uid=giftapi_orders.user_id AND e.id::text=giftapi_orders.fields_json->>'esim_id' "
                "AND e.status<>'revoked')) AND updated_at=$3 RETURNING updated_at",
                order_id, cost, version)
            if not claimed:
                return
            submitted = True
            submission_error = None
            if not is_card:
                try:
                    if topup:
                        order = await client.esim_topup(sim["iccid"], sku, order_id)
                    else:
                        order = await supplier.create_order(order_id, sku, fields, q["quote_id"])
                except Exception as exc:
                    submission_error = exc
        version = claimed
        if is_card:
            # Сначала фиксируем захват, даже если процесс оборвётся во время POST.
            try:
                order = await supplier.create_order(order_id, sku, fields, q["quote_id"])
            except GiftError as exc:
                if 400 <= exc.status < 500 and exc.status not in (408, 409):
                    return await fail(order_id, "Поставщик отклонил запрос до создания заказа.",
                                      version=version, rejected=True)
                raise
        if submission_error:
            raise submission_error
        if order.get("cost_usd"):  # точная сумма, которую списал поставщик: она видна в «Деньгах»
            await pool.execute("UPDATE giftapi_orders SET cost_usd=$2 WHERE fk_order_id=$1",
                               order_id, Decimal(order["cost_usd"]))
        await apply_result(order_id, order)
        if order.get("status") in ("created", "processing") and order.get("id"):
            asyncio.create_task(follow_up(order_id, order["id"]))
    except CardLimit:
        return await fail(order_id, "Достигнут дневной лимит закупок.", version=version, review=True)
    except Exception as e:
        code = getattr(e, "status", 0)
        if submitted and code == 409:
            try:
                if await reconcile(order_id):
                    return
            except Exception:
                pass
        # A timeout/5xx can follow a successful charge. Only GET is safe now.
        if submitted and (row.get("product") == cards.PRODUCT or not code or code >= 500 or code < 400 or code == 409):
            await notify(ADMIN_ID, f"{_supplier(order_id)} · ответ не подтверждён. "
                         f"Проверим автоматически, не выдавай повторно.\n{await order_info(order_id)}")
            return
        reason = {402: "Не хватает баланса NS Gifts. Пополни кабинет и нажми «Повторить».",
                  412: "Закупка у NS Gifts выросла больше чем на 5 %."}.get(code) if ns_topup.owns(order_id) else None
        await fail(order_id, reason or f"Не удалось подтвердить заказ ({code or type(e).__name__}).", version=version)


FOLLOW_UP_DELAYS = (3, 4, 5, 8, 10, 30, 60)  # 3 / 7 / 12 / 20 / 30 / 60 / 120 s after submission


async def follow_up(oid, uuid):
    """Telegram gifts usually land in seconds: poll briefly so the client's status
    does not wait for the webhook or the 5-minute background reconciliation."""
    pool = await get_pool()
    for delay in FOLLOW_UP_DELAYS:
        await asyncio.sleep(delay)
        try:
            if await pool.fetchval("SELECT status FROM giftapi_orders WHERE fk_order_id=$1", oid) != "processing":
                return
            await reconcile(oid, uuid)
        except Exception as e:
            logging.warning("GiftAPI follow-up %s: %s", oid, type(e).__name__)


async def owner_action(oid, action):
    pool = await get_pool()
    if action == "retry":
        old = await pool.fetchrow("SELECT * FROM giftapi_orders WHERE fk_order_id=$1 "
                                  "AND status IN ('failed','needs_review')", oid)
        if not old:
            return "Повтор недоступен. Проверь статус в заказах."
        if old.get("product") in vps.PRODUCTS:
            await pool.execute("UPDATE giftapi_orders SET status='paid',updated_at=NOW(),admin_notified_at=NULL "
                               "WHERE fk_order_id=$1 AND status IN ('failed','needs_review')", oid)
            await giftapi_fulfill_after_payment(oid)
            return "Сверяем исходную операцию Astra VPS."
        if old.get("product") == cards.PRODUCT:
            # 408/409, таймаут и 5xx сами по себе не дают права повторить POST.
            if not old.get("card_rejected") or old["giftapi_uuid"]:
                try:
                    uuid = old["giftapi_uuid"]
                    found = None if uuid else await _list_orders(oid)
                    if uuid or found != []:
                        if not uuid:
                            uuid = next(x["id"] for x in found if x["external_id"] == oid)
                        if not uuid:
                            raise GiftError()
                        await reconcile(oid, uuid)
                        return "Статус сверен. Повтор запрещён."
                except Exception:
                    return "Статус неизвестен. Повтор запрещён."
            changed = await pool.fetchval(
                "UPDATE giftapi_orders SET status='paid',updated_at=clock_timestamp(),cost_usd=NULL,"
                "card_rejected=FALSE,card_purchase_at=NULL WHERE fk_order_id=$1 AND product='payment_card' "
                "AND status IN ('failed','needs_review') AND updated_at=$2 AND giftapi_uuid IS NULL "
                "AND payment_review_at IS NULL RETURNING id", oid, old["updated_at"])
            if changed:
                await giftapi_fulfill_after_payment(oid)
            return "Проверка завершена."
        if await reconcile(oid, old["giftapi_uuid"]):
            return "Статус сверен. Повторная покупка с этим номером невозможна."
        changed = await pool.fetchval("UPDATE giftapi_orders SET status='paid',updated_at=NOW() "
                                      "WHERE fk_order_id=$1 AND status='failed' AND giftapi_uuid IS NULL "
                                      "RETURNING id", oid)
        if changed:
            await giftapi_fulfill_after_payment(oid)
        return "Проверка завершена."
    if action not in ("close", "refund"):
        return "Действие недоступно."
    refund = action == "refund"
    current = await pool.fetchrow("SELECT * FROM giftapi_orders WHERE fk_order_id=$1 "
                                  "AND status=ANY($2::text[])", oid, PROBLEM_STATUSES)
    if not current:
        return "Заказ уже обработан."
    if current.get("product") in vps.PRODUCTS:
        return "Сначала сверь операцию с Astra VPS."
    # Fresh supplier check before compensating: the order may still be delivering.
    try:
        uuid = current.get("giftapi_uuid")
        if not uuid:
            matches = await _list_orders(oid)
            uuid = next((x["id"] for x in matches if x.get("external_id") == oid), None)
        supplier = await _get_order(oid, uuid) if uuid else None
    except Exception:
        return "Не удалось сверить заказ с поставщиком. Попробуй через минуту."
    if supplier:
        if supplier.get("status") in ("created", "processing"):
            await apply_result(oid, supplier)
            return "Заказ ещё выполняется у поставщика. Возврат и закрытие недоступны."
        if supplier.get("status") == "completed" and current["status"] in ("failed", "needs_review"):
            result = await apply_result(oid, supplier)
            # Identical incomplete delivery data leaves the review row untouched.
            if result != "needs_review" and not (result is None and current["status"] == "needs_review"):
                return "Статус заказа обновлён. Проверь выдачу."
    async with pool.acquire() as conn, conn.transaction():
        row = await conn.fetchrow(
            "UPDATE giftapi_orders SET status=$2,updated_at=NOW(),completed_at=NOW(), "
            "refund_json=CASE WHEN $2='refunded' THEN COALESCE(refund_json,'{}'::jsonb) "
            "|| jsonb_build_object('method','coins') ELSE refund_json END "
            "WHERE fk_order_id=$1 AND status=ANY($3::text[]) RETURNING *",
            oid, "refunded" if refund else "completed", PROBLEM_STATUSES)
        if not row:
            return "Заказ уже обработан."
        if refund:
            if not await conn.fetchval("SELECT 1 FROM users WHERE user_id=$1 FOR UPDATE", row["user_id"]):
                raise ValueError("Покупатель не найден. Проверь заказ, монетки не зачислены.")
            await add_coins(row["user_id"], row["price_rub"], reason=f"Возврат {oid}", conn=conn)
        await conn.execute("UPDATE fk_orders SET fulfilled_at=NOW() WHERE order_id=$1", oid)
    if refund:
        await client_card(row, "↩️ Средства возвращены", f"Возврат {row['price_rub']} ₽ монетками",
                          "Монетки уже на вашем балансе, ими можно оплатить любую покупку в боте. "
                          "Баланс видно в «Моём профиле».")
    else:
        await complete(row)
    return "Возврат зачислен." if refund else "Заказ закрыт."


async def process_event(key, event, uuid):
    try:
        pool = await get_pool()
        if not await pool.fetchval(
                f"UPDATE giftapi_events SET {RETRY_SQL} WHERE idempotency_key=$1 "
                "AND handled_at IS NULL AND next_retry_at<=NOW() RETURNING 1", key):
            return
        order = await client.get_order(uuid)
        refund = order.get("refund") or {}
        if order.get("id") != uuid or (event == "order.refunded" and order.get("status") != "refunded"
                and refund.get("status") not in ("full", "partial", "refunded") and not refund.get("amount")):
            return
        oid = order.get("external_id") or ""
        if oid.startswith("gft_"):
            await apply_result(oid, order)
        await pool.execute(
            "UPDATE giftapi_events SET handled_at=NOW() WHERE idempotency_key=$1", key)
    except Exception as e:
        logging.warning("GiftAPI event %s: %s", key, type(e).__name__)


async def webhook(request):
    ts = request.headers.get("X-Timestamp", "")
    sig = request.headers.get("X-Signature", "")
    try:
        payload = await request.json()
        key, event = payload["idempotency_key"], payload["event"]
        if (not client.secret or not sig.isascii() or not ts.isdecimal() or abs(time.time() - int(ts)) > 300
                or not hmac.compare_digest(signature(client.secret, ts, event, key), sig)):
            return web.Response(status=401)
        if event not in ("order.status_changed", "order.refunded") or not isinstance(key, str) or not key:
            return web.Response(status=400)
        uuid = str(UUID(payload["data"]["order"]["id"]))
    except (KeyError, ValueError, TypeError, AttributeError):
        return web.Response(status=400)
    pool = await asyncio.wait_for(get_pool(), timeout=2)
    inserted = await asyncio.wait_for(pool.fetchval(
        "INSERT INTO giftapi_events(idempotency_key,event,order_uuid) VALUES($1,$2,$3) "
        "ON CONFLICT DO NOTHING RETURNING 1", key, event, uuid), timeout=5)
    if inserted:
        asyncio.create_task(process_event(key, event, uuid))
    return web.Response(status=204)
