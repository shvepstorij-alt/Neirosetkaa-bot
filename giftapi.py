"""GiftAPI Partner S2S, v1.2. Order POSTs are never retried on transport failures."""
import asyncio
import hashlib
import hmac
import os
import re
import time
from collections import defaultdict
from decimal import Decimal
from urllib.parse import quote as urlquote

import aiohttp

BASE = "https://api.giftapi.io/v1/partner"
PRESETS = {"stars": (50, 100, 250, 500, 1000, 2500), "premium": (3, 6, 12)}


class GiftError(Exception):
    def __init__(self, status=0):
        self.status = status
        super().__init__(f"GiftAPI HTTP {status}")


def signature(secret, timestamp, first, second):
    return hmac.new(secret.encode(), f"{timestamp}{first}{second}".encode(), hashlib.sha256).hexdigest()


def username(value):
    name = value.strip().removeprefix("@") if isinstance(value, str) else ""
    if not re.fullmatch(r"[A-Za-z0-9_]{5,32}", name):
        raise ValueError("Введи @username из 5–32 латинских букв, цифр или знаков _.")
    return name


def quantity(product, value):
    n = int(value) if re.fullmatch("[0-9]{1,5}", str(value)) else 0
    if (product == "stars" and 50 <= n <= 10000) or (product == "premium" and n in PRESETS["premium"]):
        return n
    raise ValueError("Выбери 3, 6 или 12 месяцев." if product == "premium"
                     else "Введи целое число от 50 до 10 000.")


class GiftAPI:
    def __init__(self):
        self.token = os.getenv("GIFTAPI_TOKEN", "").strip()
        self.secret = os.getenv("GIFTAPI_SECRET", "").strip()
        self.proxy = os.getenv("GIFTAPI_PROXY") or None
        self.cache = {}
        self.locks = defaultdict(asyncio.Lock)

    @property
    def ready(self):
        return bool(self.token and self.secret)

    async def _request(self, path, params=None, body=None):
        if not self.ready:
            raise GiftError(401)
        method = "GET" if body is None else "POST"
        headers = {"Authorization": "Bearer " + self.token}
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=12, connect=5)) as session:
            for attempt in range(3):
                if body and path == "/orders":
                    ts = str(int(time.time()))
                    headers.update({"X-Timestamp": ts, "X-Signature": signature(
                        self.secret, ts, body["item"]["sku_id"], body["external_id"])})
                delay = 2 ** attempt
                try:
                    async with session.request(method, BASE + path, json=body, params=params,
                                               proxy=self.proxy, headers=headers, allow_redirects=False) as r:
                        if r.status == 429 and attempt < 2:
                            retry = r.headers.get("Retry-After", "")
                            delay = int(retry) if retry.isdecimal() else delay
                            if delay > 60:
                                raise GiftError(429)
                        elif r.status >= 500 and method == "GET" and attempt < 2:
                            pass
                        elif 200 <= r.status < 300:
                            data = await r.json()
                            if not data.get("success") or data.get("data") is None:
                                raise GiftError(r.status)
                            return data
                        else:
                            raise GiftError(r.status)
                except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
                    if method != "GET" or attempt == 2:
                        raise GiftError() from None
                await asyncio.sleep(delay)

    async def _catalog(self, path, **params):
        async with self.locks[path]:
            old = self.cache.get(path)
            if old and time.monotonic() - old[0] < 600:
                return old[1]
            try:
                if path.startswith("/catalog/products/"):
                    result = (await self._request(path))["data"]
                else:
                    result = []
                    seen = set()
                    while True:
                        page = await self._request(path, {**params, "per_page": 200, "locale": "en"})
                        result.extend(page["data"])
                        cursor = (page.get("meta") or {}).get("next_cursor")
                        if not cursor:
                            break
                        if cursor in seen:
                            raise GiftError()
                        seen.add(cursor)
                        params["cursor"] = cursor
                if not result:
                    raise GiftError()
                self.cache[path] = time.monotonic(), result
                return result
            except (GiftError, KeyError, TypeError):
                if old:
                    return old[1]
                raise

    async def me(self):
        return (await self._request("/me"))["data"]["partner"]

    async def balance(self):
        return (await self._request("/balance"))["data"]

    async def products(self):
        return await self._catalog("/catalog/products", include_skus="true")

    async def product(self, uuid):
        return await self._catalog("/catalog/products/" + urlquote(uuid, safe=""))

    async def pricelist(self):
        return await self._catalog("/catalog/pricelist")

    async def quote(self, sku, fields):
        return (await self._request("/catalog/quote", body={"sku_id": sku, "fields": fields}))["data"]

    async def create_order(self, external_id, sku, fields, quote_id):
        return (await self._request("/orders", body={
            "external_id": external_id, "item": {"sku_id": sku, "fields": fields},
            "quote_id": quote_id}))["data"]

    async def get_order(self, uuid):
        return (await self._request("/orders/" + urlquote(uuid, safe="")))["data"]

    async def list_orders(self, external_id):
        return (await self._request("/orders", {"external_id": external_id}))["data"]


def resolve_offer(products, prices, product, count, recipient):
    """Match a unique Telegram SKU. The fields belong to Product, not ProductDetail."""
    offers = []
    for p in products:
        title = p["name"].lower()
        if not re.search(r"\btelegram\s+" + product + r"\b", title):
            continue
        fields = {f["code"]: f for f in p.get("fields", [])}
        names = [k for k, f in fields.items() if "username" in
                 re.sub("[^a-z]", "", (k + " " + f.get("name", "")).lower())]
        if not names:
            names = [k for k, f in fields.items() if k not in ("amount", "quantity") and f.get("type") == "string"]
        if len(names) != 1:
            continue
        values = {names[0]: recipient}
        custom = p.get("denomination_type") == "custom"
        if "quantity" in fields:
            values["quantity"] = count if product == "stars" and not custom else 1
        if custom:
            values["amount"] = count
        if any(f.get("required") and k not in values for k, f in fields.items()):
            continue
        for sku in p.get("skus", []):
            price = prices.get(sku["id"])
            if not price or price.get("stock", 0) <= 0:
                continue
            if product == "premium" or (not custom and "quantity" not in fields):
                attrs = sku.get("attributes") or {}
                term = attrs.get("validity_period") or attrs.get("denomination") or ""
                if not re.search(r"(?<!\d)" + str(count) + r"(?!\d)", f"{sku['name']} {term}"):
                    continue
            units = values.get("quantity", 1)
            if price.get("max_per_order") and units > price["max_per_order"]:
                continue
            if custom:
                rate = 1 if price["currency"] == "USD" else price.get("rate")
                if not rate:
                    continue
                cost = (count * Decimal(str(rate)) * (1 + Decimal(str(price.get("markup_percent") or 0))/100)
                        + Decimal(str(price.get("markup_fixed") or 0)))
            elif price["currency"] == "USD":
                cost = Decimal(str(price["price"])) * units
            else:
                continue
            if cost > 0:
                offers.append((sku["id"], values, cost))
    if len(offers) != 1:
        raise GiftError()
    return offers[0]


client = GiftAPI()
