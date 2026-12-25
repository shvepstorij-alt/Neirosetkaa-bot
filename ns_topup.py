"""Telegram Stars, Premium и пополнение Steam через NS Gifts: тот же интерфейс заказа, что у giftapi.client.

Номер заказа у поставщика выводится из нашего, поэтому повтор после обрыва связи
находит уже созданный заказ, а повторная оплата того же номера у NS невозможна (409).
"""
import hashlib
import re
from decimal import Decimal
from uuid import UUID

import aiohttp

from runtime_state import rt
from giftapi import GiftError
from ns_gifts import get_stock_cached

PREFIX = "gft_ns_"
_CATEGORIES = {"stars": "telegram stars", "premium": "telegram premium"}
_UNPAID, _CANCELLED, _DONE, _REFUNDED = 0, 5, 2, 7
_MAX_ATTEMPTS = 10


def owns(oid):
    return oid.startswith(PREFIX)


def _api():
    if not rt.nsgifts_client:
        raise GiftError(503)
    return rt.nsgifts_client


async def catalog():
    stock = await get_stock_cached(_api())
    if not stock.get("categories"):
        raise GiftError(503)
    return stock["categories"]


def resolve(categories, product, count, recipient):
    """(sku, fields, usd) единственной позиции в наличии с таким количеством или сроком."""
    found = []
    for cat in categories:
        if str(cat.get("category_name", "")).strip().lower() != _CATEGORIES[product]:
            continue
        fields = {}
        for f in cat.get("fields") or []:
            if f["key"] == "quantity":
                fields["quantity"] = 1
            elif f.get("type") == "string" and f.get("required"):
                fields[f["key"]] = recipient
            elif f.get("required"):
                raise GiftError()
        if len([k for k in fields if k != "quantity"]) != 1:
            raise GiftError()
        for svc in cat.get("services") or []:
            number = re.search(r":\s*(\d+)\s", svc["service_name"])
            usd = Decimal(str(svc["price"]))
            if (number and int(number[1]) == count and svc.get("in_stock", 0) > 0
                    and svc.get("currency") == "USD" and usd > 0):
                found.append((f"ns:{svc['service_id']}", fields, usd))
    if len(found) != 1:
        raise GiftError()
    return found[0]


async def steam():
    """(sku, цена за 1 $ номинала, минимум, максимум, шаг). service_id=1 закреплён в документации NS.
    Товар называется «RU | KZ | UA»: долларовые кошельки в нём не заявлены."""
    for cat in await catalog():
        for svc in cat.get("services") or []:
            if svc["service_id"] != 1:
                continue
            fields = {f["key"]: f for f in cat.get("fields") or []}
            price, amount = Decimal(str(svc["price"])), fields.get("amount") or {}
            if (not {k for k, f in fields.items() if f.get("required")} <= {"account", "amount"}
                    or "account" not in fields or None in (amount.get("min"), amount.get("max"))
                    or svc.get("in_stock", 0) <= 0 or svc.get("currency") != "USD" or price <= 0):
                raise GiftError()
            return ("ns:1", price, *(Decimal(str(amount[k])) for k in ("min", "max")),
                    Decimal(str(amount.get("step") or "0.01")))
    raise GiftError()


async def quote(sku, fields):
    for cat in await catalog():
        for svc in cat.get("services") or []:
            if f"ns:{svc['service_id']}" == sku and svc.get("in_stock", 0) > 0:
                total = Decimal(str(svc["price"]))
                extra = {}
                if "amount" in fields:  # Steam: цена указана за 1 $ номинала
                    total = (total * Decimal(str(fields["amount"]))).quantize(Decimal("0.0001"))
                    extra = {"amount": fields["amount"], "denomination_currency": "USD"}
                return {"currency": svc.get("currency"), "quote_id": str(total), "total_amount": str(total), **extra}
    raise GiftError()


def _custom_id(oid, attempt):
    return str(UUID(bytes=hashlib.sha256(f"{oid}:{attempt}".encode()).digest()[:16], version=4))


async def _info(custom_id):
    """Заказ у поставщика или None, если такого номера там нет."""
    try:
        info = await _api().order_info(custom_id)
    except aiohttp.ClientResponseError as e:
        if e.status == 404:
            return None
        raise
    return dict(info, status=int(info["status"]))


async def _current(oid):
    """(номер, заказ) последней попытки. Отменённый без оплаты заказ пропускаем."""
    for attempt in range(_MAX_ATTEMPTS):
        custom_id = _custom_id(oid, attempt)
        info = await _info(custom_id)
        if not info or info["status"] != _CANCELLED:
            return custom_id, info
    raise GiftError(429)


def _order(oid, custom_id, status, note=None):
    return {"id": custom_id, "external_id": oid, "status": status,
            "items": [{"supplier": "nsgifts", "error_message": note}]}


async def create_order(oid, sku, fields, quote_id):
    api = _api()
    custom_id, info = await _current(oid)
    if info and info["status"] != _UNPAID:
        raise GiftError(409)
    if info:
        # У неоплаченного заказа NS сумму не отдаёт. Номер прежний, поэтому второй покупки не будет.
        total = info.get("total_price") or quote_id
    else:
        total = (await api.create_order(int(sku.removeprefix("ns:")), fields=fields,
                                        custom_id=custom_id))["total_to_pay"]
    # Неоплаченный заказ поставщик сам отменит через 15 минут.
    if Decimal(str(total)) > Decimal(quote_id) * Decimal("1.05"):
        raise GiftError(412)
    paid = await api.pay_order(custom_id)
    status = paid.get("status")
    if status == "insufficient":
        raise GiftError(402)
    if status not in ("completed", "in_progress", "refunded"):
        raise GiftError()
    order = _order(oid, custom_id, "processing" if status == "in_progress" else status, None if status == "completed" else paid.get("note"))
    return dict(order, cost_usd=str(total))


async def get_order(oid, custom_id):
    info = await _info(custom_id)
    if not info:
        raise GiftError(404)
    status = {_DONE: "completed", _REFUNDED: "refunded", _CANCELLED: "cancelled"}.get(info["status"], "processing")
    return _order(oid, custom_id, status)


async def list_orders(oid):
    """Оплаченный заказ с нашим номером. Неоплаченный не считается покупкой: его можно оплатить повторно."""
    custom_id, info = await _current(oid)
    return [{"id": custom_id, "external_id": oid}] if info and info["status"] != _UNPAID else []
