"""GiftAPI Partner S2S, v1.2. Order POSTs are never retried on transport failures."""
import asyncio
import hashlib
import hmac
import logging
import os
import re
import time
from collections import defaultdict
from decimal import Decimal
from urllib.parse import quote as urlquote

import aiohttp

BASE = "https://api.giftapi.io/v1/partner"
PRESETS = {"stars": (50, 100, 250, 500, 1000, 2500), "premium": (3, 6, 12),
           "steam": (300, 500, 1000, 2000)}


class GiftError(Exception):
    def __init__(self, status=0):
        self.status = status
        super().__init__(f"GiftAPI HTTP {status}")


class InvalidSteamAmount(ValueError):
    """The requested amount cannot be purchased at the current limits or rate."""


WARM_PATHS = {"/catalog/products": {"include_skus": "true"}, "/catalog/pricelist": {}}
SNAPSHOT_RE = re.compile(r"\btelegram\s+(stars|premium)\b|\bsteam\b.*\btop[\s-]*up\b|\btop[\s-]*up\b.*\bsteam\b", re.I)


def signature(secret, timestamp, first, second):
    return hmac.new(secret.encode(), f"{timestamp}{first}{second}".encode(), hashlib.sha256).hexdigest()


def username(value):
    name = value.strip().removeprefix("@") if isinstance(value, str) else ""
    if not re.fullmatch(r"[A-Za-z0-9_]{5,32}", name):
        raise ValueError("Введи @username из 5–32 латинских букв, цифр или знаков _.")
    return name


def steam_login(value):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_]{2,64}", value):
        raise ValueError("Введи логин Steam из 2–64 латинских букв, цифр или знаков _. Ник и почта не подходят.")
    return value


def quantity(product, value, minimum=100, maximum=15000):
    if product == "steam":
        if re.fullmatch("[0-9]{1,9}", str(value)) and minimum <= int(value) <= maximum:
            return int(value)
        raise InvalidSteamAmount(f"Введи целую сумму от {minimum} до {maximum} ₽.")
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
        self._next_status = 0.0
        self._next_purchase = 0.0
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
                if method == "POST" and (path in ("/orders", "/catalog/quote")
                                         or re.fullmatch(r"/esim/[0-9]+/topup", path)):
                    # Shared one-token bucket, refilled every 0.5 s (120/min), including retries.
                    async with self.locks["purchase_rate"]:
                        delay = self._next_purchase - time.monotonic()
                        if delay > 0:
                            await asyncio.sleep(delay)
                        self._next_purchase = time.monotonic() + 60 / 120
                if path.startswith("/services/esim/"):
                    # Space all status calls, including retries and manual refreshes.
                    async with self.locks["status_rate"]:
                        delay = self._next_status - time.monotonic()
                        if delay > 0:
                            await asyncio.sleep(delay)
                        self._next_status = time.monotonic() + 1.01
                if body and (path == "/orders" or path.startswith("/esim/")):
                    first = body["item"]["sku_id"] if path == "/orders" else path.split("/")[2]
                    ts = str(int(time.time()))
                    headers.update({"X-Timestamp": ts, "X-Signature": signature(
                        self.secret, ts, first, body["external_id"])})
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

    async def _pages(self, path, **params):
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
        return result

    async def esim_catalog(self):
        return await asyncio.gather(
            self._pages("/catalog/products", type="esim", include_skus="true"),
            self._pages("/catalog/pricelist", type="esim"))

    async def fresh_product(self, uuid):
        return (await self._request("/catalog/products/" + urlquote(uuid, safe="")))["data"]

    async def invalidate_esim_status(self, iccid):
        path = f"/services/esim/{iccid}/status"
        async with self.locks[path]:
            self.cache.pop(path, None)

    async def esim_status(self, iccid):
        if not re.fullmatch("[0-9]+", iccid):
            raise GiftError()
        path = f"/services/esim/{iccid}/status"
        async with self.locks[path]:
            old = self.cache.get(path)
            if old and time.monotonic() - old[0] < 60:
                return old[1]
            data = (await self._request(path))["data"]
            if (data.get("sim") or {}).get("iccid") != iccid:
                raise GiftError()
            entry = self.cache[path] = time.monotonic(), data

            def expire():
                if self.cache.get(path) is entry:
                    self.cache.pop(path)
                    if not self.locks[path].locked():
                        self.locks.pop(path)

            asyncio.get_running_loop().call_later(60, expire)
            return data

    async def esim_topup(self, iccid, sku, external_id):
        if not re.fullmatch("[0-9]+", iccid):
            raise GiftError()
        return (await self._request(f"/esim/{iccid}/topup", body={
            "external_id": external_id, "sku_uuid": sku}))["data"]

    async def _catalog(self, path, **params):
        # Прайс поставщика — 20 тысяч позиций, качается до минуты. Клиент его не ждёт:
        # отдаём сохранённый (не старше часа), а свежий тянет фоновый цикл warm().
        # Точную цену перед оплатой всё равно подтверждает client.quote().
        old = self.cache.get(path)
        if path in WARM_PATHS and old and time.monotonic() - old[0] < 3600:
            return old[1]
        async with self.locks[path]:
            old = self.cache.get(path)
            if old and time.monotonic() - old[0] < 600:
                return old[1]
            try:
                if path.startswith("/catalog/products/"):
                    result = (await self._request(path))["data"]
                else:
                    result = await self._pages(path, **params)
                if not result:
                    raise GiftError()
                self.cache[path] = time.monotonic(), result
                return result
            except (GiftError, KeyError, TypeError):
                if old:
                    return old[1]
                raise

    async def warm(self):
        """Скачать каталог и прайс заново, не блокируя тех, кто читает старые."""
        for path, params in WARM_PATHS.items():
            result = await self._pages(path, **params)
            if not result:
                raise GiftError()
            self.cache[path] = time.monotonic(), result
        return self.snapshot()

    def snapshot(self):
        """Только Steam, Stars и Premium: этого хватает витрине сразу после перезапуска."""
        products = [p for p in self.cache["/catalog/products"][1] if SNAPSHOT_RE.search(
            p["name"] + " " + ((p.get("category") or {}).get("name") or ""))]
        skus = {s["id"] for p in products for s in p.get("skus", [])}
        prices = [p for p in self.cache["/catalog/pricelist"][1] if p.get("sku_id") in skus]
        return {"ts": int(time.time()), "products": products, "prices": prices}

    def restore(self, snap):
        age = time.time() - snap["ts"]
        if not 0 <= age < 3600 or not snap["products"] or not snap["prices"]:
            return False
        for path, key in (("/catalog/products", "products"), ("/catalog/pricelist", "prices")):
            self.cache.setdefault(path, (time.monotonic() - age, snap[key]))
        return True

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


_REGION_EXCLUSION = re.compile(
    r"\b(?:non|no|not|except\w*|excl(?:ud\w*|usion)?|outside|without|minus|"
    r"restricted|unsupported|unavailable|blocked|кроме|без|не|вне|исключ\w*|недоступ\w*)\b",
    re.IGNORECASE,
)


def _steam_region(item):
    """True for CIS, None for neutral, False for conflicting or unknown regions."""
    name = (item.get("name") or "").lower().replace("_", " ")
    if _REGION_EXCLUSION.search(name):
        return False
    cis = bool(re.search(r"\b(?:cis|снг)\b", name))
    for source in (item, item.get("attributes") or {}):
        for key in ("region", "country"):
            if source.get(key):
                if str(source[key]).strip().lower() not in ("cis", "снг"):
                    return False
                cis = True
    neutral = re.sub(
        r"\b(?:steam|wallet|top[\s-]*ups?|games?|gaming|usd|custom|denomination|amount|variable|balance|"
        r"account|recharge|region|only|for|регион|только|для|пополнение|кошелька|сумма|cis|снг)\b",
        "", name)
    if re.search(r"[^\W\d_]", neutral):
        return False
    return True if cis else None


def _steam_limits(amount, sources):
    limits = {"min": [], "max": [], "step": []}
    for source in (*sources, amount, amount.get("validation") or {}):
        for key, values in limits.items():
            # GiftAPI отдаёт "step": null, когда шага нет: это «не задано», а не ошибка.
            if source.get(key) is not None:
                value = Decimal(str(source[key]))
                if not value.is_finite() or value < 0 or (key == "step" and not value):
                    raise ValueError
                values.append(value)
    low, high = max(limits["min"]), min(limits["max"])
    if low > high:
        raise ValueError
    default_step = Decimal("1" if amount.get("type") == "integer" else "0.01")
    return low, high, max(limits["step"], default=default_step)


def steam_denomination(*currencies):
    values = [value for value in currencies if value is not None and value != ""]
    if not values or any(value != "USD" for value in values):
        logging.warning("Steam denomination currency missing or conflicting: %r", values)
        raise ValueError("Пополнение Steam временно недоступно. Не удалось подтвердить номинал в USD.")
    return "USD"


def steam_sku(products, prices):
    """Only the CIS custom USD wallet, never regional vouchers or a guessed SKU."""
    matches = []
    for p in products:
        category = p.get("category") or {}
        title = (p["name"] + " " + (category.get("name") or "")).lower()
        if not (re.search(r"\bsteam\b", title) and re.search(r"\btop[\s-]*up\b", title)
                and p.get("denomination_type") == "custom"):
            continue
        fields = {f["code"]: f for f in p.get("fields", [])}
        accounts = [k for k, f in fields.items() if k.lower() == "account"
                    or (f.get("name") or "").strip().lower() == "account"]
        if len(accounts) != 1 or any(f.get("required") and k not in (*accounts, "quantity", "amount")
                                     for k, f in fields.items()):
            continue
        regions = (_steam_region(p), _steam_region(category))
        for sku in p.get("skus", []):
            assertions = (*regions, _steam_region(sku))
            if False in assertions or True not in assertions:
                continue
            price = prices.get(sku["id"], {})
            if (price.get("stock", 0) <= 0
                    or price.get("denomination_type", "custom") != "custom"):
                continue
            rules = [sku, price]
            currencies = []
            for source in (p, sku, price):
                currencies.extend((source.get("denomination_currency"),
                                   (source.get("attributes") or {}).get("denomination_currency")))
                denomination = source.get("custom_denomination")
                if isinstance(denomination, dict):
                    rules.append(denomination)
                    currencies.extend((denomination.get("currency"), denomination.get("denomination_currency")))
            # PricelistItemCustom.currency is the denomination, unlike quote.currency.
            currencies.append(sku.get("currency"))
            if price.get("denomination_type") == "custom" or price.get("currency") != "USD":
                # An untyped USD price alone does not establish the denomination.
                currencies.append(price.get("currency"))
            try:
                currency = steam_denomination(*currencies)
                low, high, step = _steam_limits(fields.get("amount", {}), rules)
            except (ValueError, ArithmeticError):
                continue
            matches.append((sku["id"], accounts[0], "quantity" in fields, low, high, step, currency))
    if len(matches) != 1:
        raise GiftError()
    return matches[0]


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
