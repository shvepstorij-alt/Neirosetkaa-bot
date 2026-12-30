"""Shared checkout and settings for the Telegram and WebApp storefronts."""
import asyncio
import json
import logging
import re
import secrets
import time
from datetime import datetime, timezone, timedelta
from decimal import Decimal, ROUND_HALF_UP
from uuid import UUID

from aiohttp import web, ClientSession, ClientTimeout, ClientError
from db import get_pool, get_setting, set_setting, deduct_coins
from giftapi import (PRESETS, GiftError, InvalidSteamAmount, client, quantity,
                     username, steam_denomination, steam_login, steam_sku)
from ns_gifts import calc_price_rub
import gift_cards as cards
import gift_esim as esim
import gift_vps as vps
import ns_topup
import service_faq
from esim_countries import NAMES, POPULAR

SETTINGS = {
    **{k: ("giftapi:" + k, v) for k, v in cards.DEFAULTS.items()},
    "rate": ("nsgifts_usd_rate", "100"),
    "markup": ("giftapi_markup", "12"),
    "stars": ("giftapi_markup:stars", ""),
    "premium": ("giftapi_markup:premium", ""),
    "threshold": ("giftapi_balance_threshold", "20"),
    "steam": ("giftapi_markup:steam", ""),
    "starsOn": ("giftapi:enabled:stars", "0"),
    "premiumOn": ("giftapi:enabled:premium", "0"),
    "card": ("giftapi_markup:card", "15"),
    "cardOn": ("giftapi:enabled:card", "0"),
    "steamOn": ("giftapi:enabled:steam", "0"),
    "vps": ("astravps:markup", "10"),
    "vpsOn": ("astravps:enabled", "0"),
    "vpsPopular": ("astravps:popular", ""),
    "vpsThreshold": ("astravps:threshold", "1000"),
    "esim": ("giftapi_markup:esim", "10"),
    "esimMinMargin": ("giftapi_min_margin:esim", "49"),
    "esimOn": ("giftapi:enabled:esim", "0"),
    "esimVoiceOn": ("giftapi:enabled:esim_voice", "1"),
    "esimNotifyOn": ("esim_notify", "1"),
    "esimPopular": ("esim_popular", POPULAR),
    "steamAdj": ("steam_adj", "0"),
    "steamMin": ("steam_min_rub", "100"),
    "steamMax": ("steam_max_rub", "15000"),
}


async def card_visible(uid, cfg=None):
    if uid:
        from config import is_admin
        if is_admin(uid):
            return True
    return await enabled(cards.PRODUCT, cfg)


async def card_access(uid):
    """Выключение раздела останавливает продажи, но не отбирает уже оплаченное."""
    return await card_visible(uid) or bool(await (await get_pool()).fetchval(
        "SELECT 1 FROM giftapi_orders g JOIN fk_orders f ON f.order_id=g.fk_order_id AND f.user_id=g.user_id "
        "WHERE g.user_id=$1 AND g.product='payment_card' AND f.status='paid' LIMIT 1", uid))


async def require_card(uid, db=None):
    from config import is_admin
    if not cards.key_ready():
        raise ValueError(cards.UNAVAILABLE)
    if not is_admin(uid):
        flag = (await db.fetchval("SELECT value FROM settings WHERE key='giftapi:enabled:card' FOR SHARE")
                if db is not None else await get_setting("giftapi:enabled:card", "0"))
        if flag != "1":
            raise ValueError(cards.UNAVAILABLE)


async def enabled(product, cfg=None):
    if product == cards.PRODUCT:
        return cards.key_ready() and (cfg["cardOn"] if cfg is not None else
                                      await get_setting("giftapi:enabled:card", "0")) == "1"
    if product in vps.PRODUCTS:
        return vps.client.ready and (cfg.get("vpsOn") if cfg is not None else
                                     await get_setting("astravps:enabled", "0")) == "1"
    if product in esim.PRODUCTS:
        return (cfg["esimOn"] if cfg is not None else await get_setting("giftapi:enabled:esim", "0")) == "1"
    if cfg is not None:
        return product in PRESETS and cfg[product + "On"] == "1"
    return product in PRESETS and await get_setting("giftapi:enabled:" + product, "0") == "1"


async def sync_menu():
    """Показывает или прячет кнопки GiftAPI в главном меню по флагам из админки."""
    from keyboards import set_gift_buttons
    set_gift_buttons(await enabled("stars"), await enabled("premium"), await enabled("steam"),
                     await enabled("esim"), await enabled("vps"), await enabled(cards.PRODUCT))


async def settings():
    rows = await (await get_pool()).fetch("SELECT key,value FROM settings WHERE key = ANY($1)",
                                          [key for key, _ in SETTINGS.values()])
    values = {row["key"]: row["value"] for row in rows}
    return {k: values.get(key, default) for k, (key, default) in SETTINGS.items()}


def validate(key, value):
    if key.endswith("On"):
        if type(value) is not bool:
            raise ValueError("Выбери режим выдачи.")
        return str(int(value))
    if key == "cardVerified":
        from config import SHOP_CATALOG
        keys = [k.strip() for k in str(value).split(",")] if value else []
        if len(set(keys)) != len(keys) or any(k not in SHOP_CATALOG for k in keys):
            raise ValueError("Укажи ключи сервисов каталога через запятую.")
        return ",".join(keys)
    if key in ("cardDaily", "cardTotal"):
        if not re.fullmatch("[1-9][0-9]{0,5}", str(value)) or int(value) > 100000:
            raise ValueError("Лимит закупок от 1 до 100000.")
        return str(value)
    if key in cards.FEES:
        raw = str(value).strip().replace(",", ".")
        high = 100 if key == "cardPercent" else 50
        if not re.fullmatch(r"[0-9]{1,3}(?:\.[0-9]{1,2})?", raw) or Decimal(raw) > high:
            raise ValueError(f"Введи число от 0 до {high}, до двух знаков после запятой.")
        return raw
    if key == "esimPopular":
        codes = [s.strip().upper() for s in str(value).split(",")]
        if any(c not in NAMES for c in codes) or len(set(codes)) != len(codes):
            raise ValueError("Укажи коды направлений через запятую без повторов, например TR,AE,EU,GLOBAL.")
        return ",".join(codes)
    if key == "vpsPopular":
        if not str(value).strip():
            return ""
        codes = [s.strip() for s in str(value).split(",")]
        if (len(codes) > 5 or len(set(codes)) != len(codes)
                or any(not re.fullmatch("0|[1-9][0-9]{0,8}", c) for c in codes)):
            raise ValueError("Укажи до пяти индексов тарифов через запятую без повторов.")
        return ",".join(codes)
    if key in ("esimMinMargin", "vpsThreshold"):
        if not re.fullmatch("[0-9]{1,9}", str(value).strip()):
            raise ValueError("Введи целое число рублей от 0.")
        return str(int(value))
    raw = str(value).strip().replace(",", ".")
    if key == "steamAdj":
        if not re.fullmatch(r"[+-]?[0-9]{1,2}(?:\.[0-9]{1,6})?", raw) or abs(Decimal(raw)) > 20:
            raise ValueError("Введи поправку от −20 до +20 %.")
        return raw.lstrip("+")
    if key in ("steamMin", "steamMax"):
        if not re.fullmatch("[1-9][0-9]{0,8}", raw):
            raise ValueError("Введи положительную целую сумму в рублях.")
        return raw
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
    if body.get("cardOn"):
        cards.cipher()
    if body.get("vpsOn") and not vps.client.ready:
        raise ValueError("Сначала задай ASTRAVPS_API_KEY.")
    if not client.ready and any(k.startswith("giftapi:enabled:") and v == "1" for k, v in changes):
        raise ValueError("Сначала задай GIFTAPI_TOKEN и GIFTAPI_SECRET.")
    async with (await get_pool()).acquire() as conn, conn.transaction():
        audit = {k: validate(k, body[k]) for k in SETTINGS if k.startswith("card") and k in body}
        if audit:
            from config import ADMIN_ID
            await conn.execute("INSERT INTO card_settings_log(actor,changes) VALUES($1,$2)",
                               ADMIN_ID, json.dumps(audit))
        if "steamMin" in body or "steamMax" in body:
            limits = await conn.fetch("SELECT key,value FROM settings WHERE key IN "
                                      "('steam_min_rub','steam_max_rub') ORDER BY key FOR UPDATE")
            current = {r["key"]: r["value"] for r in limits}
            current.update(changes)
            if int(current["steam_min_rub"]) > int(current["steam_max_rub"]):
                raise ValueError("Минимум пополнения Steam не может быть больше максимума.")
        await conn.executemany("INSERT INTO settings(key,value) VALUES($1,$2) "
                               "ON CONFLICT(key) DO UPDATE SET value=excluded.value", changes)
    from common import _INJECT_CACHE
    _INJECT_CACHE.clear()
    try:
        await sync_menu()
    except Exception as e:
        logging.warning("GiftAPI menu sync: %s", type(e).__name__)


_DIAG_KEYS = ("id", "name", "type", "denomination_type", "denomination_currency", "currency",
              "custom_denomination", "attributes", "stock", "price", "min", "max", "step",
              "code", "required", "options", "region")


def _diag_trim(obj, depth=0):
    """Только описательные поля каталога: без цен партнёра в деталях и без лишнего шума."""
    if depth > 4:
        return "…"
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            if k in _DIAG_KEYS or k in ("category", "fields", "skus"):
                out[k] = _diag_trim(v, depth + 1)
        return out
    if isinstance(obj, list):
        return [_diag_trim(v, depth + 1) for v in obj[:12]]
    return obj


async def steam_diagnostics():
    """Сырой вид позиций Steam Top Up из каталога + причина, почему автоподбор их не взял."""
    from giftapi import steam_sku
    products, prices = await asyncio.gather(client.products(), client.pricelist())
    index = {p.get("sku_id"): p for p in prices}
    found = [p for p in products if re.search(r"steam", p.get("name", ""), re.I)
             and re.search(r"top[\s-]*up|wallet|пополн", p.get("name", ""), re.I)
             and not re.search(r"\bcode|card|voucher|gift\b", p.get("name", ""), re.I)]
    try:
        verdict = "Автоподбор: OK · " + json.dumps(steam_sku(products, index)[0], ensure_ascii=False)
    except Exception as e:
        verdict = f"Автоподбор: позиция НЕ подобрана ({type(e).__name__})"
    # Пополнение по логину (Top Up) — первым; коды регионов (fixed) нам здесь не нужны.
    top = [p for p in found if re.search(r"top[\s-]*up", p.get("name", ""), re.I)
           or p.get("denomination_type") == "custom"]
    parts = [verdict, f"Похожих позиций: {len(found)}, из них пополнение по логину: {len(top)}",
             "Пополнение: " + (", ".join(p.get("name", "?") for p in top) or "не найдено"),
             "Прочие: " + ", ".join(p.get("name", "?") for p in found if p not in top)]
    for p in (top or found)[:3]:
        skus = p.get("skus") or []
        parts.append(json.dumps({"product": _diag_trim(p),
                                 "pricelist": [_diag_trim(index.get(s.get("id"), {})) for s in skus[:6]]},
                                ensure_ascii=False, indent=1))
    return "\n\n".join(parts)


async def diagnostics(action, dest="TR"):
    if action == "esim":
        return await esim.diagnostics(await settings(), dest)
    if action == "steam":
        return await steam_diagnostics()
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


class _SteamDenominationChanged(GiftError):
    def __str__(self):
        return "Номинал Steam изменился. Выбери сумму заново."


def quote_cost(q, fields, *, steam=False, catalog_currency=None):
    amount_changed = fields.get("amount") is not None and q.get("amount") != fields["amount"]
    if steam:
        steam_denomination(catalog_currency, q.get("denomination_currency"))
        if amount_changed:
            raise _SteamDenominationChanged()
    if q.get("currency") != "USD" or not q.get("quote_id"):
        raise GiftError()
    if q.get("quantity", 1) != fields.get("quantity", 1):
        raise GiftError()
    if amount_changed:
        raise GiftError()
    usd = Decimal(str(q["total_amount"]))
    if not usd.is_finite() or usd <= 0:
        raise GiftError()
    return usd


CURRENCIES = {"RUB": "₽", "KZT": "₸", "UAH": "₴", "USD": "$"}
STEAM_NOTE = "Точную сумму зачислит Steam по своему курсу."
_cbr_lock = asyncio.Lock()
_cbr_retry_at = 0.0


def _rates(data):
    rates = {}
    for code in ("USD", "KZT", "UAH"):
        item = data["Valute"][code]
        value = Decimal(str(item["Value"])) / Decimal(str(item["Nominal"]))
        if not value.is_finite() or value <= 0:
            raise ValueError
        rates[code] = value
    return rates


async def _fetch_cbr():
    async with ClientSession(timeout=ClientTimeout(total=5)) as session:
        async with session.get("https://www.cbr-xml-daily.ru/daily_json.js") as response:
            response.raise_for_status()
            return await response.json(content_type=None)


async def cbr_rates():
    global _cbr_retry_at
    async with _cbr_lock:
        old = None
        try:
            cache = json.loads(await get_setting("steam_cbr_cache", "") or "{}")
            old = _rates(cache), int(cache["ts"])
            if 0 <= time.time() - old[1] < 3600:
                return old
        except (KeyError, TypeError, ValueError, ArithmeticError):
            pass
        if time.monotonic() >= _cbr_retry_at:
            try:
                data = await _fetch_cbr()
                rates = _rates(data)
            except (ClientError, OSError, asyncio.TimeoutError, ValueError, TypeError, KeyError, ArithmeticError):
                _cbr_retry_at = time.monotonic() + 60
            else:
                ts = int(time.time())
                await set_setting("steam_cbr_cache", json.dumps({"ts": ts, "Valute": {
                    code: data["Valute"][code] for code in rates}}))
                return rates, ts
        if old:
            return old
        raise ValueError("Пополнение Steam временно недоступно. Не удалось получить курс ЦБ. Попробуй позже.")


async def steam_rates():
    """Extension point for steam-currency.ru when STEAM_CURRENCY_TOKEN is supported."""
    return (await cbr_rates())[0]


async def cbr_info():
    try:
        rates, ts = await cbr_rates()
        stamp = datetime.fromtimestamp(ts, timezone(timedelta(hours=3)))
        saved = " · сохранённый курс" if time.time() - ts >= 3600 else ""
        return f"ЦБ · 1 $ = {rates['USD']} ₽ · обновлено {stamp:%d.%m.%Y %H:%M} МСК{saved}"
    except ValueError:
        return "Курс ЦБ временно недоступен."


def steam_amount(rub, currency, rates, adjustment, low, high, step):
    factor = 1 + Decimal(adjustment) / 100
    units = Decimal(rub) / (rates["USD"] * factor * step)
    usd = units.to_integral_value(rounding=ROUND_HALF_UP) * step
    if usd <= 0 or not low <= usd <= high:
        raise InvalidSteamAmount(f"Для Steam доступно от {low} до {high} $. После пересчёта выходит {usd} $. Измени сумму.")
    if currency == "USD":
        approx = float(usd)
    else:
        rub_per_unit = 1 if currency == "RUB" else rates[currency]
        amount = usd * rates["USD"] / rub_per_unit * factor
        approx = float(amount.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))
    return float(usd), approx


STEAM_CURRENCY_HINT = ("💡 Как узнать валюту: открой любую игру в Steam. "
                       "Валюта цены (₽, ₸, ₴ или $) и есть валюта твоего кошелька.")


def _num(value, digits=0):
    text = f"{value:,.{digits}f}".replace(",", " ").replace(".", ",")
    return text


def steam_estimate(details):
    """«≈ 1 667 ₸» — примерная сумма на кошельке Steam в валюте аккаунта."""
    if details["currency"] == "USD":
        return f"≈ {_num(details['approx'], 2)} $"
    return f"≈ {_num(round(details['approx']))} {CURRENCIES[details['currency']]}"


def _steam_rate_note(rates, currency="RUB", adjustment=0):
    """«1 $ ≈ 464 ₸» в валюте аккаунта. Источник курса клиенту не называем."""
    if currency == "USD":
        return ""
    factor = 1 + Decimal(str(adjustment or 0)) / 100
    per_usd = rates["USD"] * factor / (1 if currency == "RUB" else rates[currency])
    return f"1 $ ≈ {_num(per_usd, 2 if per_usd < 100 else 0)} {CURRENCIES[currency]}"


def steam_line(rub, pay, usd, rate_note="", *, currency="RUB", estimate=None, short=False):
    """«Пополнение ≈ 1 667 ₸ на Steam — к оплате 340 ₽ (≈ 3,60 $ · 1 $ ≈ 464 ₸)»."""
    usd_text = f"≈ {_num(usd, 2)} $"
    if currency == "USD":
        top, info = usd_text, []
    else:
        # Для ₽-аккаунта показываем выбранную сумму: «≈ 1 000 ₽», а не «≈ 1 001 ₽» из-за центов.
        top = f"≈ {_num(rub)} ₽" if currency == "RUB" or not estimate else estimate
        # Старые заказы хранили «курс ЦБ …» — клиенту источник курса не показываем.
        note = rate_note if rate_note and "ЦБ" not in rate_note else ""
        info = [usd_text, note]
    if short:  # подпись кнопки: Telegram обрезает длинный текст
        return f"Пополнение {top} — к оплате {_num(pay)} ₽"
    extra = " · ".join(filter(None, info))
    return f"Пополнение {top} на Steam — к оплате {_num(pay)} ₽" + (f" ({extra})" if extra else "")


def steam_fields(details):
    return details.get("fields") or {"account": details["account"], "amount": details["amount"]}


def steam_limits(cfg):
    return int(cfg["steamMin"]), int(cfg["steamMax"])


async def _steam_source(currency):
    """(sku, поле логина, есть quantity, минимум, максимум, шаг, валюта номинала, закупка за 1 $, надбавка).

    Рубли, тенге и гривны дешевле у NS Gifts. Доллары и случаи, когда NS недоступен, идут через GiftAPI."""
    if currency in ("RUB", "KZT", "UAH"):
        try:
            sku, unit, low, high, step = await ns_topup.steam()
            return sku, "account", False, low, high, step, "USD", unit, Decimal(0)
        except GiftError:
            logging.warning("NS Gifts Steam unavailable, using GiftAPI")
    products, prices = await asyncio.gather(client.products(), client.pricelist())
    index = {p["sku_id"]: p for p in prices}
    found = steam_sku(products, index)
    price = index[found[0]]
    return (*found, 1 + Decimal(str(price.get("markup_percent") or 0)) / 100,
            Decimal(str(price.get("markup_fixed") or 0)))


async def _steam_options(cfg, error=None, *, count=None, currency="RUB"):
    low, high = steam_limits(cfg)
    presets = [n for n in PRESETS["steam"] if low <= n <= high]
    if error is not None:
        return dict(ok=False, min=low, max=high, presets=presets, error="invalid_amount", msg=str(error))
    if not isinstance(currency, str) or currency not in CURRENCIES:
        raise ValueError("Выбери валюту кошелька Steam.")
    if count is not None:
        result = dict(ok=True, rub=quantity("steam", count, low, high))
        items = [result]
    else:
        items = [{"rub": n} for n in presets]
        result = dict(ok=True, min=low, max=high, presets=items)
    try:
        _, _, _, minimum, maximum, step, _, factor, fixed = await _steam_source(currency)
        rate = float(validate("rate", cfg["rate"]))
        markup = float(validate("markup", cfg["steam"] or cfg["markup"]))
        rates = await steam_rates()
        result["rate_note"] = _steam_rate_note(rates, currency, cfg["steamAdj"])
        for item in items:
            try:
                usd, approx = steam_amount(item["rub"], currency, rates, cfg["steamAdj"], minimum, maximum, step)
            except InvalidSteamAmount:
                if count is not None:
                    raise
                continue
            cost = Decimal(str(usd)) * factor + fixed
            item.update(usd=usd, pay=calc_price_rub(float(cost), rate, markup))
            if currency != "RUB":  # для ₽ показываем выбранную сумму
                item["estimate"] = steam_estimate(dict(approx=approx, currency=currency))
    except InvalidSteamAmount:
        raise
    except Exception as exc:
        # A preview is optional. The exact quote still validates the order.
        logging.warning("Steam preview unavailable: %s", type(exc).__name__)
    return result


async def offers(product, recipient="", count=None, *, exact=False, currency="RUB", cfg=None):
    if cfg is None:
        cfg = await settings()
    if product not in PRESETS or not await enabled(product, cfg):
        raise ValueError("Услуга выключена. Открой магазин заново.")
    rate = float(validate("rate", cfg["rate"]))
    markup = float(validate("markup", cfg[product] or cfg["markup"]))
    if product == "steam":
        steam_login(recipient)
        count = quantity(product, count, *steam_limits(cfg))
        if not isinstance(currency, str) or currency not in CURRENCIES:
            raise ValueError("Выбери валюту кошелька Steam.")
    if product == "steam":
        sku, code, has_qty, low, high, step, catalog_currency, *_ = await _steam_source(currency)
        rates = await steam_rates()
        amount, approx = steam_amount(count, currency, rates, cfg["steamAdj"], low, high, step)
        details = dict(account=recipient, amount=amount, currency=currency, approx=approx,
                       rate_note=_steam_rate_note(rates, currency, cfg["steamAdj"]))
        if catalog_currency:
            details["denomination_currency"] = catalog_currency
        # Preserve the supplier's exact field codes across payment and recovery.
        if code != "account" or has_qty:
            details["fields"] = {code: recipient, "amount": amount, **({"quantity": 1} if has_qty else {})}
        fields = steam_fields(details)
        quote = await (ns_topup if sku.startswith("ns:") else client).quote(sku, fields)
        usd = quote_cost(quote, fields, steam=True, catalog_currency=catalog_currency)
        return {count: (calc_price_rub(float(usd), rate, markup), sku, details, usd)}
    categories = await ns_topup.catalog()
    result = {}
    for n in ([count] if count is not None else PRESETS[product]):
        try:
            sku, fields, usd = ns_topup.resolve(categories, product, n, recipient)
            if exact:
                usd = quote_cost(await ns_topup.quote(sku, fields), fields)
            result[n] = (calc_price_rub(float(usd), rate, markup), sku, fields, usd)
        except GiftError:
            if count is not None:
                raise
    if not result:
        raise GiftError()
    return result


async def _require_voice_sale(db, voice):
    if voice is not True:
        raise ValueError("Обнови каталог.")
    # On the checkout connection, keep the switches locked through the reservation.
    switches = (SETTINGS["esimOn"], SETTINGS["esimVoiceOn"])
    rows = await db.fetch("SELECT key,value FROM settings WHERE key = ANY($1) ORDER BY key FOR SHARE",
                          [key for key, _ in switches])
    cfg = {r["key"]: r["value"] for r in rows}
    if any(cfg.get(key, default) != "1" for key, default in switches):
        raise ValueError("Тариф недоступен. Обнови каталог.")


async def _unfinished_topup(db, uid, sim_id, *, voice, recover=False):
    if type(sim_id) is not int or not 0 < sim_id < 2**63:
        raise ValueError("eSIM не найдена.")
    row = await db.fetchrow(
        "SELECT g.checkout_id,g.created_at<NOW()-INTERVAL '1 minute' AS stale "
        "FROM giftapi_orders g JOIN fk_orders f ON f.order_id=g.fk_order_id "
        "JOIN giftapi_esims e ON e.uid=g.user_id AND e.id=$2 AND e.status<>'revoked' "
        "WHERE g.user_id=$1 AND g.product='esim_topup' AND g.fields_json->>'esim_id'=e.id::text "
        "AND g.status NOT IN ('completed','refunded','cancelled') AND f.status IN ('pending','paid') "
        "ORDER BY g.id LIMIT 1", uid, sim_id)
    if row:
        checkout = await _existing_checkout(db, uid, row["checkout_id"], voice=voice, recover=recover and row["stale"])
        if checkout and checkout["ok"]:
            return dict(checkout, existing=True)


async def _existing_checkout(db, uid, checkout_id, recover=False, *, voice=False, card_request=None):
    row = await db.fetchrow(
        "SELECT g.fk_order_id, g.checkout_url, g.price_rub, g.product, g.quantity, g.sku_id, "
        "g.fields_json->>'kind' AS kind, f.amount_rub, f.status, f.payment_method "
        "FROM giftapi_orders g JOIN fk_orders f ON f.order_id=g.fk_order_id "
        "WHERE g.user_id=$1 AND f.user_id=g.user_id AND g.checkout_id=$2 AND (g.product<>'esim_topup' OR EXISTS ("
        "SELECT 1 FROM giftapi_esims e WHERE e.uid=g.user_id AND e.id::text=g.fields_json->>'esim_id' "
        "AND e.status<>'revoked'))", uid, checkout_id)
    if not row:
        return None
    if row.get("product") == cards.PRODUCT:
        await require_card(uid, db)
        if not card_request or card_request != (
                row.get("kind") or "issue", row["quantity"], row["payment_method"],
                row["price_rub"] - int(row["amount_rub"])):
            return cards.INVALID
    elif card_request:
        return cards.INVALID
    oid, rest = row["fk_order_id"], int(row["amount_rub"])
    if row["status"] not in ("pending", "paid"):
        return {"ok": False, "orderId": oid, "error": "closed", "msg": "Счёт закрыт. Обнови заказ."}
    status, url = row["status"], row["checkout_url"]
    pending_voice = status == "pending" and row.get("product") in esim.PRODUCTS and row.get("kind") == "voice"
    if pending_voice:
        await _require_voice_sale(db, voice)
    if recover and status == "pending":
        # The first request may have died after the debit commit (worker restart).
        # Finish it without debiting again: fk_mark_paid / the URL write are idempotent.
        if not rest:
            await recover_coin_order(oid, uid, row["price_rub"])
            status = await db.fetchval("SELECT status FROM fk_orders WHERE order_id=$1", oid)
        elif not url:
            if card_request:
                url = await _claimed_payment_link(db, oid, uid, rest, row["payment_method"],
                                                  row["price_rub"] - rest, is_card=True)
                await require_card(uid, db)
            elif row.get("product") in vps.PRODUCTS:
                url = await _vps_payment_link(db, oid, uid, rest, row["payment_method"], row["price_rub"] - rest)
            else:
                url = await _payment_link(oid, uid, rest, row["payment_method"])
                if pending_voice:
                    await _require_voice_sale(db, voice)
    if card_request:
        url = cards.payment_url(url) if status == "pending" and url else None
    paid = status == "paid"
    return {"ok": True, "orderId": oid, "url": url, "paidByCoins": not rest and paid,
            "paid": paid, "price": row["price_rub"], "rest": rest,
            **({"addonLabel": vps.ADDONS.get(row.get("sku_id"))} if row.get("product") == "vps_addon" else {}),
            **({"renewMonths": row["quantity"]} if row.get("product") == "vps_renew" else {}),
            "coinsUsed": row["price_rub"] - rest,
            **({} if paid or rest else {"msg": "Проверяем оплату монетками. Не плати повторно."})}


async def _create_payment_url(oid, uid, rest, method):
    from common import fk_create_order
    from config import fk_pay_url
    url = (await fk_create_order(float(rest), oid, uid, payment_id=36)
           if method == "card" else fk_pay_url(rest, oid))
    if not url:
        raise ValueError("Ссылку создать не удалось. Попробуй ещё раз чуть позже.")
    return url


async def _payment_link(oid, uid, rest, method):
    url = await _create_payment_url(oid, uid, rest, method)
    await (await get_pool()).execute(
        "UPDATE giftapi_orders SET checkout_url=$2 WHERE fk_order_id=$1 AND checkout_url IS NULL", oid, url)
    return url


async def _vps_payment_link(pool, oid, uid, rest, method, coins):
    return await _claimed_payment_link(pool, oid, uid, rest, method, coins)


async def _claimed_payment_link(pool, oid, uid, rest, method, coins, *, is_card=False):
    from common import _web_pay_rollback
    # Claim outside the checkout transaction. A restart releases the claim by
    # timeout. Only the current claimant can publish the link or cancel it.
    claim = await pool.fetchval(
        "UPDATE giftapi_orders g SET next_retry_at=clock_timestamp()+INTERVAL '90 seconds' "
        "FROM fk_orders f WHERE g.fk_order_id=$1 AND g.user_id=$2 AND g.status='pending' "
        "AND f.order_id=g.fk_order_id AND f.status='pending' AND g.checkout_url IS NULL "
        "AND g.next_retry_at<=clock_timestamp() RETURNING g.next_retry_at", oid, uid)
    if claim:
        try:
            url = await _create_payment_url(oid, uid, rest, method)
            if is_card:
                cards.payment_url(url)
        except Exception:
            await _web_pay_rollback(oid, uid, coins, link_claim=claim)
            raise ValueError("Ссылку создать не удалось. Обнови заказ.") from None
        saved = await pool.fetchval(
            "UPDATE giftapi_orders SET checkout_url=$2,next_retry_at=NOW() WHERE fk_order_id=$1 "
            "AND status='pending' AND checkout_url IS NULL AND next_retry_at=$3 RETURNING checkout_url",
            oid, url, claim)
        if saved:
            return saved
    existing = await pool.fetchval(
        "SELECT checkout_url FROM giftapi_orders WHERE fk_order_id=$1 AND status='pending'", oid)
    if not existing:
        raise ValueError("Проверяем счёт. Повтори проверку чуть позже, повторно платить не нужно.")
    return existing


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


class _ResumeVpsCheckout(Exception):
    """Release the server lock before recovering a missing link or coin payment."""


async def _esim_offer(pool, uid, body, cfg):
    if not await enabled("esim", cfg):
        raise ValueError("Услуга eSIM выключена.")
    dest = str(body.get("dest", "")).upper()
    sim = sim_id = None
    if body.get("product") == "esim_topup":
        sim = await esim.renewable(pool, uid, body.get("esim_id"))
        dest, sim_id = sim["dest"], sim["id"]
    plans = esim.available((await esim.catalog()).get(dest, []), cfg, sim)
    plan = next((p for p in plans if p["sku"] == body.get("sku")), None)
    if not plan:
        raise ValueError("Тариф недоступен. Выбери другой.")
    if plan["kind"] == "voice" and body.get("voice") is not True:
        raise ValueError("Обнови каталог.")
    # ProductDetail has current stock. Never use stale catalog data to authorize a debit.
    product = await client.fresh_product(plan["product_id"])
    current = next((s for s in product["skus"] if s["id"] == plan["sku"]), None)
    if (esim.destination(product) != dest or esim.KINDS[product["attributes"]["esim_package_type"]] != plan["kind"]
            or not current or current.get("stock", 0) <= 0):
        raise ValueError("Тариф закончился. Выбери другой.")
    fields = {"quantity": 1}
    cost = quote_cost(await client.quote(plan["sku"], fields), fields)
    return dict(plan, cost=cost), sim_id


async def esim_api(uid, action, body):
    pool = await get_pool()
    if action == "my":
        rows = await pool.fetch(
            "SELECT id,order_id,dest,sku_name,status,can_renew,rem_gb,total_gb,expires_at,"
            "jsonb_build_object('unlimited',details->'unlimited','kind',details->'kind','number',details->'number') AS details "
            "FROM giftapi_esims WHERE uid=$1 ORDER BY id DESC", uid)
        return dict(ok=True, esims=[esim.summary(r) for r in rows])
    if action in ("card", "status"):
        row = await esim.owned(pool, uid, body.get("esim_id"))
        if action == "status":
            row = await esim.refresh(pool, row)
        elif not row.get("last_checked_at"):
            try:
                row = await esim.refresh(pool, row)
            except Exception as exc:
                logging.warning("GiftAPI eSIM card refresh: %s", type(exc).__name__)
                row = await esim.owned(pool, uid, row["id"])
        card = await asyncio.to_thread(esim.card, row)
        order = await pool.fetchrow(
            "SELECT f.num, g.price_rub, g.fields_json FROM giftapi_orders g "
            "JOIN fk_orders f ON f.order_id=g.fk_order_id WHERE g.user_id=$1 AND g.fk_order_id=$2",
            uid, row["order_id"])
        if order and order.get("fields_json"):
            plan = json.loads(order["fields_json"])
            card.update(num=order["num"], price=order["price_rub"],
                        plan={k: plan[k] for k in ("networks", "country_names", "connectivity") if k in plan})
        return dict(ok=True, esim=card)
    if action in ("pay", "topup/pay"):
        return await checkout(uid, dict(body, product="esim_topup" if action == "topup/pay" else "esim"))
    cfg = await settings()
    if not await enabled("esim", cfg):
        raise ValueError("Услуга eSIM выключена.")
    voice = body.get("voice") is True
    if not voice and action in ("directions", "plans", "topup/plans"):
        cfg = dict(cfg, esimVoiceOn="0")
    if action in ("topup/plans", "topup/check"):
        pending = await _unfinished_topup(pool, uid, body.get("esim_id"), voice=voice, recover=True)
        if pending:
            return dict(ok=True, checkout=pending)
    if action in ("check", "topup/check"):
        t, _ = await _esim_offer(pool, uid, dict(body, product="esim_topup" if action == "topup/check" else "esim"), cfg)
        return dict(ok=True, plan=esim.public_plan(t, cfg), price=esim.retail(t, cfg))
    if action == "directions":
        data = await esim.storefront(cfg)
        all_dirs = {d["dest"]: d for d in esim.directions(data)}
        for key, direction in all_dirs.items():
            default = [t for t in data[key] if t["kind"] == "data"]
            direction.update(price=esim.retail(default[0], cfg) if default else None,
                             country_count=max(t["country_count"] for t in default or data[key]))
        query = str(body.get("q", "")).strip()
        matches = esim.directions(data, query) if query else all_dirs.values()
        return dict(ok=True, directions=[all_dirs[d["dest"]] for d in matches],
                    popular=[all_dirs[k] for k in cfg["esimPopular"].split(",") if k in all_dirs],
                    faq=service_faq.public(service_faq.ESIM))
    if action in ("plans", "topup/plans"):
        dest = str(body.get("dest", "")).upper()
        sim = None
        if action == "topup/plans":
            sim = await esim.renewable(pool, uid, body.get("esim_id"))
            dest = sim["dest"]
        plans = esim.available((await esim.catalog()).get(dest, []), cfg, sim)
        kinds = sorted({p["kind"] for p in plans})
        kind = (None if sim else body.get("kind")) or (kinds[0] if kinds else "data")
        plans = [p for p in plans if p["kind"] == kind]
        terms = [term for term in esim.TERMS if esim.filter_days(plans, term)]
        plans = esim.filter_days(plans, body.get("term"))
        offset = body.get("offset", 0)
        if type(offset) is not int or offset < 0:
            raise ValueError("Неверная страница.")
        selected = plans[offset:offset+20] if body.get("all") is True else esim.best(plans)
        return dict(ok=True, dest=dest, kinds=kinds, kind=kind, terms=terms, total=len(plans),
                    plans=[esim.public_plan(t, cfg) for t in selected])
    raise ValueError("Неизвестный запрос eSIM.")


_PROMO_KEYS = {"esim": "esim", "esim_topup": "esim", "vps": "vps", "vps_renew": "vps", "vps_addon": "vps", "sms": "sms"}


# Решение владельца 25.12.2026: на эти пополнения не действует ни один промокод.
_NO_PROMO = {cards.PRODUCT: "выпуск карты", "steam": "пополнение Steam", "stars": "Telegram Stars", "premium": "Telegram Premium"}


class PromoError(ValueError):
    """The code does not apply; the full price must not be charged silently."""


def promo_code(value):
    return str(value or "").strip().upper()[:32]


async def promo_percent(uid, code, product):
    from db import check_promo_for_user
    if not code:
        raise PromoError("Введи промокод")
    if product in _NO_PROMO:
        raise PromoError(f"На {_NO_PROMO[product]} промокоды не действуют")
    if product not in _PROMO_KEYS:
        raise PromoError("Промокод не действует на эту услугу")
    ok, msg, promo = await check_promo_for_user(code, uid)
    if not ok:
        raise PromoError(msg or "Промокод недействителен")
    if promo["kind"] != "percent" or not 0 < int(promo["value"]) < 100:
        raise PromoError("Этот промокод не даёт скидку на покупки")
    if promo.get("service_key") and promo["service_key"] != _PROMO_KEYS[product]:
        raise PromoError("Промокод действует для другого сервиса")
    if _PROMO_KEYS[product] in (promo.get("exclude_keys") or "").split(","):
        raise PromoError(f"Промокод {code} не действует на эту услугу")
    return int(promo["value"])


def promo_price(price, percent):
    # Same rounding as the WebApp: half a ruble goes up.
    return max(1, int(price * (100 - percent) / 100 + 0.5))


async def checkout(uid, body, *, card=None):
    from common import deliver_coin_order, _web_pay_rollback
    product = body.get("product")
    is_card = product == cards.PRODUCT
    card_request = None
    if is_card:
        await require_card(uid)
        cfg = await settings()
        if body.get("consent") is not True or body.get("termsVersion") != cards.texts(cfg)["termsVersion"]:
            return cards.CONSENT
        n = cards.amount(body.get("quantity"))
        kind = body.get("kind")
        if kind not in cards.KINDS or (kind == "topup" and not await cards.has_card(await get_pool(), uid)):
            return cards.INVALID
        # Монетки входят в запрос: повтор того же счёта с другой суммой монеток недопустим.
        with_coins = body.get("useCoins") is True or body.get("method") == "coins"
        card_request = kind, n, body.get("method"), body.get("expCoins") if with_coins else 0
        if body.get("method") not in ("coins", "sbp", "card"):
            raise ValueError("Выбери способ оплаты.")
    steam = product == "steam"
    is_esim = product in esim.PRODUCTS
    is_vps = product in vps.PRODUCTS
    if is_vps and not await enabled(product):
        raise ValueError("Услуга VPS выключена.")
    if not is_card and not is_esim and not is_vps:
        recipient = (steam_login if steam else username)(body.get("username"))
        n = body.get("quantity") if steam else quantity(product, body.get("quantity"))
    method = body.get("method")
    if method not in ("coins", "sbp", "card"):
        raise ValueError("Выбери способ оплаты.")
    try:
        checkout_id = UUID(str(body.get("checkout_id")))
    except ValueError:
        raise ValueError("Подтверждение устарело. Открой заказ заново.") from None
    pool = await get_pool()
    voice = body.get("voice") is True
    existing = await _existing_checkout(pool, uid, checkout_id, voice=voice, recover=True, card_request=card_request)
    if existing:
        return existing
    if product == "esim_topup":
        pending = await _unfinished_topup(pool, uid, body.get("esim_id"), voice=voice, recover=True)
        if pending:
            return pending
    # Replays above must still work after the owner changes the ruble limits.
    if steam:
        cfg = await settings()
    options = {"currency": body.get("currency"), "cfg": cfg} if steam else {}
    try:
        if is_card:
            price, sku, fields, usd = await cards.offer(n, cfg, kind=kind)
            fields["channel"] = "chat" if card else "app"
        elif is_vps:
            fields, price = await vps.offer(pool, uid, body, await settings())
            fields["card"] = card or {"chat": uid, "msg": None}
            n = 1 if product == "vps_addon" else vps.MONTHS[fields["period"]]
            sku, usd = fields.get("addon") or str(fields["idx"]), Decimal(0)
        elif is_esim:
            cfg = await settings()
            plan, sim_id = await _esim_offer(pool, uid, body, cfg)
            n, price, sku, usd = 1, esim.retail(plan, cfg), plan["sku"], plan["cost"]
            fields = {k: plan[k] for k in ("sku", "dest", "dest_name", "name", "gb", "days", "unlimited", "can_renew")}
            if plan["kind"] == "voice":
                fields.update(kind="voice", minutes=plan["minutes"], sms=plan["sms"])
            if not sim_id:
                networks = [{k: net.get(k) for k in ("network_name", "four_G", "five_G")}
                            for net in plan["networks"] if net.get("network_name")]
                fields.update(networks=networks, connectivity=plan["connectivity"],
                              country_names=esim.public_plan(plan, cfg)["country_names"])
            fields["card"] = card or {"chat": uid, "msg": None}
            if sim_id:
                fields["esim_id"] = sim_id
        else:
            items = await offers(product, recipient, n, exact=True, **options)
            n, (price, sku, fields, usd) = next(iter(items.items()))
    except (InvalidSteamAmount, _SteamDenominationChanged) as e:
        return await _steam_options(cfg, e)
    estimate = {"estimate": steam_estimate(fields), "amount": fields["amount"],
                "rate_note": fields["rate_note"]} if steam else {}
    # The storefront discounts the full price itself, so replies about a new price carry the full one.
    full_price, promo = price, promo_code(body.get("promo"))
    if promo:
        try:
            price = promo_price(price, await promo_percent(uid, promo, product))
        except PromoError as e:
            return {"ok": False, "error": "promo", "msg": str(e)}
    if body.get("expPrice") != price or (steam and body.get("expEstimate") != estimate["estimate"]):
        return {"ok": False, "error": "stale", "price": full_price, **estimate,
                "msg": ("Цена обновилась. Проверь суммы и подтверди ещё раз." if steam else
                        f"Цена обновилась до {price} ₽. Проверь сумму и подтверди ещё раз.")}
    if steam and body.get("amount") != fields["amount"]:
        return await _steam_options(cfg, "Курс обновился. Выбери сумму заново.")
    if is_card:
        b = await cards.client.balance()
        available = Decimal(str(b["available_balance"]))
        if b.get("currency") != "USD" or not available.is_finite():
            return cards.OFF
        if available < usd:
            await save_settings({"cardOn": False})
            return cards.OFF
    use_coins = body.get("useCoins") is True or method == "coins"
    coins = body.get("expCoins", 0)
    oid = (ns_topup.PREFIX if str(sku).startswith("ns:") else "gft_") + secrets.token_hex(12)
    details = fields if is_card or steam or is_esim or is_vps else {"username": recipient, "fields": fields}
    if card and not is_esim and not is_vps:
        # Keep Telegram presentation metadata separate from the supplier's fields.
        details = dict(details, card=card)
    snapshot = json.dumps(details)
    voice_order = is_esim and fields.get("kind") == "voice"
    try:
        async with pool.acquire() as conn, conn.transaction():
            if product in ("vps_renew", "vps_addon"):
                sid = fields["server_id"]
                server = await vps.owned(conn, uid, sid, lock=True)
                if any(server[k] != fields[k] for k in ("os", *vps.RESOURCES)):
                    raise ValueError("Конфигурация изменилась. Обнови заказ.")
                pending = await vps.pending_server_order(conn, uid, sid)
                if pending:
                    raise _ResumeVpsCheckout(pending)
                if product == "vps_addon":
                    if server["status"] != "active":
                        raise ValueError("Опция недоступна.")
                    if fields["addon"] == "upgrade" and (
                            not server["expires_at"] or server["expires_at"].isoformat() != fields["expires_at"]):
                        raise ValueError("Срок аренды изменился. Пересчитай доплату.")
                    if fields["addon"] == "change-ip" and server["ip"] != fields["args"]["expected_ip"]:
                        raise ValueError("Обнови IP сервера перед оплатой.")
            if product == "esim_topup":
                # Serialize different checkout IDs for the same SIM before reserving coins.
                if not await conn.fetchval(
                        "SELECT id FROM giftapi_esims WHERE uid=$1 AND id=$2 AND status<>'revoked' FOR UPDATE",
                        uid, sim_id):
                    raise ValueError("eSIM не найдена.")
                pending = await _unfinished_topup(conn, uid, sim_id, voice=voice)
                if pending:
                    return pending
            if is_card:
                await require_card(uid, conn)
                await conn.execute("SELECT pg_advisory_xact_lock($1::bigint)", uid)
                if kind == "topup" and not await cards.has_card(conn, uid):
                    return cards.INVALID
                if await conn.fetchval(
                        "SELECT COUNT(*) FILTER(WHERE f.status='pending')>=3 OR "
                        "COUNT(*) FILTER(WHERE g.created_at>NOW()-INTERVAL '1 minute')>=3 "
                        "FROM giftapi_orders g JOIN fk_orders f ON f.order_id=g.fk_order_id "
                        "WHERE g.user_id=$1 AND g.product='payment_card' AND g.checkout_id<>$2",
                        uid, checkout_id) is True:
                    return cards.LIMIT
            if voice_order:
                await _require_voice_sale(conn, voice)
            # A concurrent insert waits for the winner to commit before returning no row.
            reserved = await conn.fetchval(
                "INSERT INTO giftapi_orders(user_id,fk_order_id,external_id,product,sku_id,fields_json,"
                "quantity,price_usd,price_rub,checkout_id) VALUES ($1,$2,$2,$3,$4,$5,$6,$7,$8,$9) "
                "ON CONFLICT (user_id,checkout_id) DO NOTHING RETURNING id",
                uid, oid, product, sku, snapshot, n, usd, price, checkout_id)
            if not reserved:
                if is_vps:
                    raise _ResumeVpsCheckout(checkout_id)
                return await _existing_checkout(conn, uid, checkout_id, voice=voice, card_request=card_request)
            if is_card:
                await conn.execute("UPDATE giftapi_orders SET card_consent_at=NOW(),card_terms_version=$3 "
                                   "WHERE fk_order_id=$1 AND user_id=$2", oid, uid, body["termsVersion"])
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
                "INSERT INTO fk_orders(order_id,user_id,credits,amount_rub,pack,coins_spent,payment_method,promo_code) "
                "VALUES ($1,$2,0,$3,$4,$5,$6,$7)", oid, uid, rest, f"gft:{product}:{n}", coins, method, promo or None)
    except _ResumeVpsCheckout as resume:
        existing = await _existing_checkout(pool, uid, resume.args[0], recover=True)
        if not existing:
            raise ValueError("Обнови заказ.")
        return dict(existing, existing=True) if existing["ok"] else existing
    except _BalanceChanged:
        return {"ok": False, "error": "price_changed", "price": full_price, "balance": balance, **estimate,
                "msg": "Баланс изменился. Проверь сумму монеток и подтверди ещё раз."}
    url = None
    if is_card and rest:
        url = await _claimed_payment_link(pool, oid, uid, rest, method, coins, is_card=True)
        try:
            await require_card(uid)
            cards.payment_url(url)
        except Exception:
            # Счёт клиент не увидит, поэтому монетки возвращаем сразу.
            await _web_pay_rollback(oid, uid, coins)
            raise
    elif rest and is_vps:
        url = await _vps_payment_link(pool, oid, uid, rest, method, coins)
    elif rest:
        try:
            url = await _payment_link(oid, uid, rest, method)
            if voice_order:
                await _require_voice_sale(pool, voice)
        except Exception:
            await _web_pay_rollback(oid, uid, coins)
            raise ValueError("Ссылку создать не удалось. Попробуй ещё раз или выбери другой способ.")
    elif not await deliver_coin_order(oid, uid, price):
        if is_card:
            # Монетки уже списаны: показываем заказ, а не «раздел недоступен».
            return {"ok": True, "orderId": oid, "url": None, "paidByCoins": False,
                    "price": price, "rest": 0, "coinsUsed": coins}
        raise ValueError("Проверяем оплату. Не плати повторно, проверь «Мои покупки».")
    return {"ok": True, "orderId": oid, "url": url, "paidByCoins": not rest,
            "price": price, "rest": rest, "coinsUsed": coins}


def register_vps_routes(app):
    app.router.add_post("/api/astravps/webhook", vps.webhook)
    app.router.add_post("/api/tg/vps/backups/off", tg_api)
    app.router.add_post("/api/tg/vps/ipv6/delete", tg_api)
    app.router.add_post("/api/tg/vps/{action}", tg_api)
    app.router.add_post("/api/tg/card/{action}", tg_api)


async def tg_api(request):
    from common import _verify_tg_init_data, _web_access_denied
    if request.path.startswith("/api/tg/card/"):
        def response(data, status=200):
            return web.json_response(data, status=status, headers={"Cache-Control": "no-store"})
        try:
            body = await request.json()
            if not isinstance(body, dict):
                return response(cards.INVALID)
            uid = _verify_tg_init_data(body.get("initData") or "")
            if not uid or (await _web_access_denied(uid))[0]:
                return response(cards.error("invalid", "Открой магазин заново в Telegram."), 403)
            return response(await cards.api(int(uid), request.path.split("/")[-1], body))
        except Exception as exc:
            logging.warning("Card API: %s", type(exc).__name__)
            return response(cards.OFF)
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
        if request.path.startswith("/api/tg/vps/"):
            result = await vps.api(int(uid), request.path.removeprefix("/api/tg/vps/"), body)
            return web.json_response(result, headers={"Cache-Control": "no-store"})
        if request.path.startswith("/api/tg/esim/"):
            result = await esim_api(int(uid), request.path.removeprefix("/api/tg/esim/"), body)
            return web.json_response(result, headers={"Cache-Control": "no-store"})
        if request.path == "/api/tg/promo":
            percent = await promo_percent(int(uid), promo_code(body.get("code")), body.get("product"))
            return web.json_response({"ok": True, "percent": percent})
        if request.path.endswith("/pay"):
            if body.get("product") == cards.PRODUCT:
                return web.json_response(cards.INVALID, headers={"Cache-Control": "no-store"})
            return web.json_response(await checkout(int(uid), body))
        product = str(body.get("product"))
        if product == cards.PRODUCT:
            if body.get("catalog") is True:
                return web.json_response({"ok": True, "visible": await enabled(cards.PRODUCT)},
                                         headers={"Cache-Control": "no-store"})
            await require_card(int(uid))
            n = cards.amount(body.get("quantity", 10))
            price, *_ = await cards.offer(n, await settings())
            return web.json_response({"ok": True, "prices": {str(n): price}},
                                     headers={"Cache-Control": "no-store"})
        if product == "steam":
            cfg = await settings()
            try:
                if "quantity" not in body or not body.get("username"):
                    if not await enabled(product, cfg):
                        raise ValueError("Услуга выключена. Открой магазин заново.")
                    result = await _steam_options(cfg, count=body.get("quantity"), currency=body.get("currency", "RUB"))
                    if "pay" in result:
                        result.update(prices={str(result["rub"]): result["pay"]}, amount=result["usd"])
                    return web.json_response(result)
                items = await offers(product, body.get("username"), body["quantity"],
                                     currency=body.get("currency"), cfg=cfg)
                n, offer = next(iter(items.items()))
            except (InvalidSteamAmount, _SteamDenominationChanged) as e:
                return web.json_response(await _steam_options(cfg, e))
            return web.json_response({"ok": True, "prices": {str(n): offer[0]},
                                      "estimate": steam_estimate(offer[2]), "amount": offer[2]["amount"],
                                      "rate_note": offer[2]["rate_note"]})
        n = quantity(product, body["quantity"]) if "quantity" in body else None
        recipient = username(body["username"]) if body.get("username") else ""
        items = await offers(product, recipient, n, exact=bool(recipient and n))
        return web.json_response({"ok": True, "prices": {str(k): v[0] for k, v in items.items()}})
    except ValueError as e:
        return web.json_response({"ok": False, "msg": str(e)})
    except Exception as e:
        logging.warning("GiftAPI shop: %s", type(e).__name__)
        return web.json_response({"ok": False, "msg": "Не удалось получить цену. Попробуй чуть позже."})
