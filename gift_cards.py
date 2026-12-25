"""Ваучер для выпуска карты. Реквизиты карты остаются на сайте Rewarble."""
import asyncio
import base64
import hashlib
import hmac
import json
import logging
import os
import re
from datetime import date
from decimal import Decimal, ROUND_HALF_UP, ROUND_CEILING
from urllib.parse import urlsplit, quote

from cryptography.fernet import Fernet, MultiFernet

from giftapi import GiftError, client
from ns_gifts import calc_price_rub

PRODUCT = "payment_card"
PRESETS = (10, 20, 30, 50)
UNAVAILABLE = "Выпуск карты временно недоступен."
ROOT = "https://rewarble.com/"
NEW = ROOT + "cards/new?brand=mastercard"
STORE = ROOT + "store"
CHECKED = "26.12.2026"
KINDS = {"issue": "Выпуск карты", "topup": "Пополнение карты"}
# Выпуск $0.99, пополнение $0.49, комиссия 4.9 %, запас $0.50.
FEES = dict(cardIssue="0.99", cardTopup="0.49", cardPercent="4.9", cardMonthly="2.49", cardReserve="0.50")
DEFAULTS = {**FEES, "cardDaily": "3", "cardTotal": "50", "cardVerified": "suno"}
NEED = [
    ("mail", "Почта", "Нужен доступ к письмам Rewarble."),
    ("user", "Имя и фамилия", "Латиницей, как в документе."),
    ("calendar", "Дата рождения", "Только с 18 лет."),
    ("globe", "Гражданство", "Укажи своё настоящее гражданство."),
    ("home", "Адрес", "Свой адрес латиницей."),
    ("phone", "Телефон", "Свой действующий номер."),
    ("id", "Документ", "Если Rewarble попросит подтвердить данные."),
    ("lock", "Анкету заполни сам на сайте Rewarble", "Укажи свои настоящие данные. Мы их не видим и не храним."),
]
CITIZENSHIP = "Гражданства РФ и РБ в анкете нет. Можно выбрать оплату по ссылке."
CHECK_SERVICE = "Проверь, принимает ли сервис предоплаченные Mastercard и работает ли он в твоей стране."
ACCEPTANCE = "Сервис сам решает, принимать ли предоплаченную карту."
INSTRUCTION = ("Войди в свой аккаунт и открой тарифы.\nВыбери месяц (Monthly), а не год (Annual), затем тариф.\n"
               "Введи данные карты, имя и адрес как в анкете карты.\nПроверь итог с налогом. Он не должен "
               "превышать остаток.\nОплати один раз. Отключи автопродление в настройках подписки.")
URLS = {"chatgpt": "https://chatgpt.com/", "claude": "https://claude.ai/", "grok": "https://grok.com/",
        "perplexity": "https://www.perplexity.ai/", "cursor": "https://cursor.com/",
        "lovable": "https://lovable.dev/", "midjourney": "https://www.midjourney.com/",
        "canva": "https://www.canva.com/", "runway": "https://runwayml.com/", "heygen": "https://www.heygen.com/",
        "elevenlabs": "https://elevenlabs.io/", "suno": "https://suno.com/pricing", "gamma": "https://gamma.app/"}
HINTS = {"suno": "По умолчанию включён год. Переключи на Monthly."}
STEPS = {"issue": ("code", "s1", "s2", "s3", "s4", "use"), "topup": ("code", "t1", "t2", "t3", "use")}
# Названия Add/Reload требуют проверки в личном кабинете.
GUIDE = {
    "s1": ("Активируй код", "Вставь код на Rewarble и укажи свою почту.", ROOT),
    "s2": ("Выбери карту", "Выбери Flex Mastercard, $ USD. Нажми Create Flex Mastercard.", NEW),
    "s3": ("Заполни анкету", "Укажи весь баланс. Введи свои настоящие данные, своё настоящее гражданство "
           "и свой адрес. На время анкеты лучше выключить VPN.", NEW),
    "s4": ("Проверь карту", "Открой карту и проверь остаток. Никому не присылай номер карты, срок и CVV.", STORE),
    "t1": ("Активируй код", "Используй ту же почту, с которой выпускал карту. Не создавай новую карту, это дороже.", ROOT),
    "t2": ("Выбери свою карту", "Открой Reward Cards, выбери свою карту и нажми Add или Reload.", STORE),
    "t3": ("Проверь остаток", "Укажи весь баланс для пополнения. Подтверди и проверь остаток на карте.", STORE),
}
TOPICS = {
    "bad": ("Код не принимается", "Скопируй код кнопкой. Проверь почту и баланс Rewarble. Если уже зачислен, продолжи шаги."),
    "mail": ("Нет письма", "Проверь адрес и папку «Спам». Подожди несколько минут, запроси письмо повторно."),
    "docs": ("Просят документы", "Указывай только свои настоящие данные. Загружай документ только на сайте Rewarble."),
    "issue": ("Нет выпуска", "Проверь доступность выпуска, баланс и заполнение анкеты. Выключи VPN. Напиши в Rewarble Support."),
    "low": ("Сумма меньше", "Сверь баланс Rewarble и историю списаний, включая обслуживание и конвертацию."),
    "declined": ("Платёж отклонён", "Сверь баланс и итог с налогом. Выбери Monthly вместо Annual. Не повторяй попытки подряд."),
    "browser": ("Сайт не открылся", "Нажми «Открыть в браузере» и войди с той же почтой."),
    "access": ("Нет доступа к почте", "Восстанови доступ у почтового сервиса. Если не выходит, обратись в Rewarble Support."),
    "frozen": ("Карта заморожена", "Обратись в Rewarble Support через свой аккаунт. Не отправляй реквизиты в чат."),
}
STATES = {
    "wait_pay": ("Счёт ждёт оплаты", "Оплати счёт один раз. Если уже оплатил, проверь статус через минуту."),
    "preparing": ("Оплата получена", "Готовим код. Подожди немного, он появится в разделе «Моя карта»."),
    "delayed": ("Выдача задерживается", "Проверяем заказ. Не плати повторно. Мы напишем в чат."),
    "review": ("Заказ на проверке", "Проверим вручную и напишем в чат. Не плати повторно."),
    "refunded": ("Возврат", "Проверь баланс монеток. Если возврата ещё нет, напиши в поддержку."),
    "done": ("Код готов", "Продолжи в разделе «Моя карта»."),
    "closed": ("Счёт закрыт", "Вернись к выбору суммы, чтобы оформить новый заказ."),
}


def texts(cfg):
    def items(rows):
        return [dict(icon=i, title=t, note=n) for i, t, n in rows]
    terms = [
        ("card", "Карту выпускает Rewarble", "Мы выдаём код. После выдачи код невозвратный."),
        ("calendar", "Обслуживание", f"${cfg['cardMonthly']} в месяц."),
        ("globe", "Конвертация", "До 4.5 % при оплате не в долларах."),
        ("id", "Анкета", "Могут попросить документы. " + CITIZENSHIP),
        ("check", "До оплаты", CHECK_SERVICE),
    ]
    version = "20261226.1-" + "-".join(cfg[k] for k in FEES)
    return dict(need=items(NEED), citizenship=CITIZENSHIP, terms=items(terms), checked=CHECKED,
                termsVersion=version, steps={k: dict(title=t, text=n, url=u) for k, (t, n, u) in GUIDE.items()},
                instruction=INSTRUCTION, acceptance=ACCEPTANCE)


def services(cfg):
    from config import SHOP_CATALOG
    verified = cfg["cardVerified"].split(",")
    return [dict(key=k, name=v["name"], url=URLS.get(k), verified=k in verified, hint=HINTS.get(k))
            for k, v in SHOP_CATALOG.items()]


def service_name(key):
    from config import SHOP_CATALOG
    return SHOP_CATALOG[key]["name"] if key in SHOP_CATALOG else "Другой сервис"


def support(row=None):
    from config import PERSONAL_USERNAME
    url = f"https://t.me/{PERSONAL_USERNAME}"
    if row:
        url += "?text=" + quote(f"Помоги с картой. Заказ #{row['num'] or row['order_id']}, шаг {row['step']}.")
    return url


async def support_context(db, uid):
    return await db.fetchrow(
        "SELECT f.num,g.fk_order_id AS order_id,COALESCE(c.step,g.status) AS step "
        "FROM giftapi_orders g JOIN fk_orders f ON f.order_id=g.fk_order_id AND f.user_id=g.user_id "
        "LEFT JOIN payment_cards c ON c.order_id=g.fk_order_id AND c.uid=g.user_id "
        "WHERE g.user_id=$1 AND g.product='payment_card' ORDER BY g.id DESC LIMIT 1", uid)


def payment_url(url):
    from config import WEBAPP_BASE_URL
    if url:
        parsed = urlsplit(url)
        host = parsed.netloc.lower()
        # FreeKassa сама выбирает поддомен страницы оплаты. Логин, порт и чужие домены не проходят.
        if parsed.scheme == "https" and host and (host == urlsplit(WEBAPP_BASE_URL).netloc or re.fullmatch(
                r"(?:[a-z0-9-]+\.)*(?:fk\.money|fk\.life|freekassa\.(?:ru|net|com))", host)):
            return url
    raise ValueError(UNAVAILABLE)


def error(code, msg):
    return dict(ok=False, error=code, msg=msg)


INVALID = error("invalid", "Проверь данные и попробуй снова.")
MISSING = error("not_found", "Не удалось найти запись. Открой «Моя карта».")
OFF = error("unavailable", UNAVAILABLE + " Попробуй позже.")
CONSENT = error("consent", "Прочитай условия и отметь согласие.")
LIMIT = error("limit", "Слишком часто. Подожди минуту или проверь открытые счета.")


def subscription_price(raw):
    if not re.fullmatch(r"[0-9]{1,3}(?:\.[0-9]{1,2})?", str(raw)) or not 0 < Decimal(str(raw)) <= 200:
        raise ValueError
    return Decimal(str(raw))


def suggested(price, kind, cfg):
    total = subscription_price(price) + Decimal(cfg["cardReserve"])
    if kind == "topup":
        total += Decimal(cfg["cardMonthly"])
    return amount(max(10, int(total.to_integral_value(rounding=ROUND_CEILING))))


def amount(value):
    if not re.fullmatch(r"[0-9]{2,3}", str(value)) or not 10 <= int(value) <= 200:
        raise ValueError("Введи целую сумму от 10 до 200 долларов.")
    return int(value)


def face(value, kind="issue", cfg=None):
    cfg = cfg or DEFAULTS
    if kind not in KINDS:
        raise ValueError
    raw = ((amount(value) + Decimal(cfg["cardReserve"])) * (1 + Decimal(cfg["cardPercent"]) / 100)
           + Decimal(cfg["cardIssue" if kind == "issue" else "cardTopup"]))
    step = Decimal("0.5")
    return (raw / step).to_integral_value(rounding=ROUND_HALF_UP) * step


def token_key():
    """Ключ из токена бота: в базе и админке его нет, хранить отдельно не нужно."""
    token = os.environ.get("BOT_TOKEN", "").strip()
    if not token:
        raise ValueError
    return base64.urlsafe_b64encode(
        hmac.new(token.encode(), b"neirosetkaa:card-voucher:v1", hashlib.sha256).digest()).decode()


def cipher():
    # CARD_VOUCHER_KEY необязателен. Если он задан, им шифруем, а ключ из токена остаётся для старых кодов.
    try:
        keys = [k.strip() for k in os.environ.get("CARD_VOUCHER_KEY", "").split(",") if k.strip()]
        if not all(re.fullmatch(r"[A-Za-z0-9_-]{43}=", k) for k in keys):
            raise ValueError
        keys.append(token_key())
        return MultiFernet([Fernet(k.encode()) for k in keys])
    except (TypeError, ValueError):
        raise ValueError("Ключ шифрования недоступен. Проверь BOT_TOKEN и CARD_VOUCHER_KEY.") from None


def key_ready():
    try:
        cipher()
        return True
    except ValueError:
        return False


def sku_id(products, prices):
    try:
        product, = (p for p in products if p.get("name") == "Rewarble Voucher USD")
        sku, = product["skus"]
        key = sku["id"]
        price, = (p for p in prices if p.get("sku_id") == key)
        if (isinstance(key, str) and key.strip() and not key.startswith("ns:")
                and product["type"] == "voucher_open_range"
                and product["denomination_type"] == price["denomination_type"] == "custom"
                and sorted(f["code"] for f in product["fields"]) == ["amount", "quantity"]
                and price["currency"] == "USD" and type(price["stock"]) is int and price["stock"] > 0
                and all(p.get("denomination_currency", "USD") == "USD" for p in (product, sku, price))):
            return key
    except (ValueError, KeyError, AttributeError, TypeError):
        pass
    raise ValueError(UNAVAILABLE)


async def catalog():
    return sku_id(*await asyncio.gather(client.products(), client.pricelist()))


async def diagnostics():
    key = "шифрование включено" if key_ready() else "шифрование не работает"
    try:
        await catalog()
        stock = "ваучер в наличии"
    except Exception:
        stock = "ваучер недоступен"
    return f"Карта · {key} · {stock}"


def cost(quote, fields):
    from gift_shop import quote_cost
    if quote.get("denomination_currency", "USD") != "USD":
        raise GiftError()
    return quote_cost(quote, fields)


async def offer(value, cfg, sku=None, kind="issue"):
    from gift_shop import validate
    fields = {"amount": float(face(value, kind, cfg)), "quantity": 1}
    sku = sku or await catalog()
    usd = cost(await client.quote(sku, fields), fields)
    price = calc_price_rub(usd, validate("rate", cfg["rate"]), validate("card", cfg["card"]))
    return price, sku, {"fields": fields, "kind": kind}, usd


def delivery(items, sku):
    """Только один завершённый товар и один однозначный код."""
    if not isinstance(items, list) or len(items) != 1:
        return None
    item = items[0]
    if (not isinstance(item, dict) or item.get("sku_id") != sku or item.get("status") != "completed"
            or item.get("refunded_amount") or item.get("quantity", 1) != 1):
        return None
    data = item.get("delivery_data")
    if not isinstance(data, list) or len(data) != 1 or not isinstance(data[0], dict):
        return None
    # По документации GiftAPI код лежит в pin, рядом serialNumber и expiration.
    codes = [data[0][k] for k in ("pin", "code", "voucher_code") if data[0].get(k)]
    if len(codes) == 1 and isinstance(codes[0], str) and re.fullmatch(r"[A-Za-z0-9_-]{4,256}", codes[0]):
        return codes[0]


async def issue(conn, row, order, code):
    payload = code if code else json.dumps(order, ensure_ascii=False)
    await conn.execute(
        "INSERT INTO payment_cards(uid,order_id,amount_usd,voucher_face,voucher_encrypted,status) "
        "VALUES($1,$2,$3,$4,$5,$6) ON CONFLICT(order_id) DO UPDATE SET "
        "voucher_encrypted=excluded.voucher_encrypted,status=excluded.status,updated_at=NOW() "
        "WHERE payment_cards.status='needs_review' AND excluded.status='active'",
        row["user_id"], row["fk_order_id"], row["quantity"], Decimal(str(json.loads(row["fields_json"])["fields"]["amount"])),
        cipher().encrypt(payload.encode()), "active" if code else "needs_review")


CARD_SQL = (
    "SELECT c.id,c.uid,c.order_id,c.step,c.amount_usd,c.activated_at,c.created_at,"
    "c.voucher_encrypted IS NOT NULL AS has_code,f.num,COALESCE(g.fields_json->>'kind','issue') AS kind "
    "FROM payment_cards c JOIN fk_orders f ON f.order_id=c.order_id "
    "JOIN giftapi_orders g ON g.fk_order_id=c.order_id "
    "WHERE c.uid=$1 AND f.user_id=c.uid AND g.user_id=c.uid AND c.status='active' "
    "AND g.product='payment_card' AND g.status='completed' ")


async def owned(db, uid, card_id=None):
    return await db.fetchrow(CARD_SQL + "AND ($2::bigint IS NULL OR c.id=$2) ORDER BY c.id DESC LIMIT 1",
                             uid, card_id)


async def has_card(db, uid):
    return bool(await db.fetchval("SELECT EXISTS (" + CARD_SQL +
                                  "AND c.issued_at IS NOT NULL AND COALESCE(g.fields_json->>'kind','issue')='issue')", uid))


async def hide_codes(db, uid, card_id, mids, bot):
    for mid in mids:
        try:
            await bot.delete_message(chat_id=uid, message_id=mid)
        except Exception:
            try:
                await bot.edit_message_text(chat_id=uid, message_id=mid, text="Код скрыт.", reply_markup=None)
            except Exception:
                continue
        await db.execute("UPDATE payment_cards SET code_messages=array_remove(code_messages,$3::bigint) "
                         "WHERE uid=$1 AND id=$2", uid, card_id, mid)


async def advance(db, uid, card_id, step):
    from config import bot
    row = await owned(db, uid, card_id)
    if not row or row["uid"] != uid:
        return MISSING
    steps = STEPS[row["kind"]]
    if step not in steps or (row["activated_at"] and step in steps[:2]):
        return INVALID
    updated = await db.fetchrow(
        "UPDATE payment_cards SET step=$3,updated_at=NOW(), "
        "activated_at=CASE WHEN $4 THEN COALESCE(activated_at,NOW()) ELSE activated_at END, "
        "issued_at=CASE WHEN $3='use' THEN COALESCE(issued_at,NOW()) ELSE issued_at END "
        "WHERE uid=$1 AND id=$2 AND status='active' AND ($4 OR activated_at IS NULL) RETURNING code_messages",
        uid, card_id, step, step in steps[2:])
    if not updated:
        return MISSING
    if step in steps[2:]:
        await hide_codes(db, uid, card_id, updated["code_messages"], bot)
    return dict(ok=True, step=step)


async def reveal(db, uid, card_id, bot=None):
    if uid <= 0:
        return MISSING
    # Не читаем секрет в истории или в инструкциях. Проверка доступа и лимит атомарны.
    row = await db.fetchrow(
        "WITH eligible AS (SELECT c.uid,c.voucher_encrypted,f.num FROM payment_cards c "
        "JOIN giftapi_orders g ON g.fk_order_id=c.order_id AND g.user_id=c.uid "
        "JOIN fk_orders f ON f.order_id=c.order_id AND f.user_id=c.uid "
        "WHERE c.uid=$1 AND c.id=$2 AND c.status='active' AND c.activated_at IS NULL "
        "AND g.product='payment_card' AND g.status='completed' FOR UPDATE OF c), "
        "claim AS (INSERT INTO card_access(uid,last_code_at) SELECT uid,NOW() FROM eligible "
        "ON CONFLICT(uid) DO UPDATE SET last_code_at=NOW() "
        "WHERE card_access.last_code_at<=NOW()-INTERVAL '10 seconds' RETURNING uid) "
        "SELECT e.uid,e.num,c.uid IS NULL AS limited, "
        "CASE WHEN c.uid IS NOT NULL THEN e.voucher_encrypted END AS voucher_encrypted "
        "FROM eligible e LEFT JOIN claim c USING(uid)", uid, card_id)
    if not row or row["uid"] != uid:
        return MISSING
    if row["limited"]:
        return LIMIT
    try:
        code = cipher().decrypt(row["voucher_encrypted"]).decode()
        if not re.fullmatch(r"[A-Za-z0-9_-]{4,256}", code):
            raise ValueError
    except Exception:
        return error("unavailable", "Не получилось открыть код. Напиши в поддержку через «Помощь».")
    if bot is None:
        return dict(ok=True, code=code)
    from aiogram.types import CopyTextButton, InlineKeyboardButton, InlineKeyboardMarkup
    try:
        markup = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="Скопировать код", copy_text=CopyTextButton(text=code))]])
        msg = await bot.send_message(chat_id=uid, text=f"Код для заказа #{row['num']}\n{code}",
                                     parse_mode=None, protect_content=True, reply_markup=markup)
    except Exception:
        return error("unavailable", "Не удалось отправить код. Открой «Моя карта» и попробуй позже.")
    # Активация из приложения могла пройти во время отправки в Telegram.
    try:
        saved = await db.fetchval(
            "UPDATE payment_cards SET code_messages=array_append(code_messages,$3::bigint) "
            "WHERE uid=$1 AND id=$2 AND activated_at IS NULL AND status='active' RETURNING id",
            uid, card_id, msg.message_id)
    except Exception:
        saved = False
    if not saved:
        await hide_codes(db, uid, card_id, [msg.message_id], bot)
        return MISSING
    return dict(ok=True)


async def price_table(cfg):
    sku = await catalog()
    result = {}
    for kind in KINDS:
        offers = await asyncio.gather(*(offer(n, cfg, sku, kind) for n in PRESETS))
        result[kind] = [dict(amount=n, price=q[0]) for n, q in zip(PRESETS, offers)]
    return result


ORDER_SQL = (
    "SELECT g.fk_order_id,g.created_at,g.quantity,g.price_rub,g.status,g.payment_review_at,"
    "g.checkout_url,COALESCE(g.fields_json->>'kind','issue') AS kind,f.status AS payment,f.amount_rub AS rest,c.id AS card_id,"
    "g.updated_at<NOW()-INTERVAL '5 minutes' AS delayed "
    "FROM giftapi_orders g JOIN fk_orders f ON f.order_id=g.fk_order_id AND f.user_id=g.user_id "
    "LEFT JOIN payment_cards c ON c.order_id=g.fk_order_id AND c.uid=g.user_id AND c.status='active' "
    "WHERE g.user_id=$1 AND g.product='payment_card' ")


async def coins(uid):
    from db import get_coins
    return max(0, int(await get_coins(uid) or 0))


def order_state(row):
    status = row["status"]
    if status == "refunded":
        return "refunded"
    if status == "completed":
        return "done" if row["card_id"] else "closed"
    if row["payment_review_at"] or status in ("failed", "needs_review", "partially_completed", "supplier_refunded"):
        return "review"
    if status == "pending" and row["payment"] == "pending":
        if row.get("rest") == 0:  # оплачено монетками, доплаты нет
            return "delayed" if row["delayed"] else "preparing"
        return "wait_pay"
    if status in ("paid", "processing"):
        return "delayed" if row["delayed"] else "preparing"
    return "closed"


async def order(db, uid, oid):
    row = await db.fetchrow(ORDER_SQL + "AND g.fk_order_id=$2", uid, oid)
    if not row:
        return MISSING
    state = order_state(row)
    title, text = STATES[state]
    url = row["checkout_url"] if state == "wait_pay" else None
    return dict(ok=True, state=state, title=title, text=text, url=payment_url(url) if url else None,
                cardId=row["card_id"] if state == "done" else None)


async def mine(db, uid):
    rows = await db.fetch(CARD_SQL + "ORDER BY c.id DESC", uid)
    orders = await db.fetch(ORDER_SQL + "ORDER BY g.id DESC", uid)
    subs = await db.fetch("SELECT id,service_key,price_usd,renewal_at,remind FROM card_subscriptions "
                          "WHERE uid=$1 ORDER BY renewal_at,id", uid)
    return dict(ok=True, cards=[
        dict(id=r["id"], kind=r["kind"], amount=r["amount_usd"], step=r["step"] if r["step"] in GUIDE else
             ("use" if r["activated_at"] else "code"), activated=bool(r["activated_at"]),
             created=r["created_at"].isoformat(), codeAvailable=not r["activated_at"] and bool(r["has_code"]))
        for r in rows], subscriptions=[
            dict(id=r["id"], service=r["service_key"], name=service_name(r["service_key"]), price=float(r["price_usd"]),
                 renewal=r["renewal_at"].isoformat(), remind=r["remind"]) for r in subs], history=[
            dict(date=r["created_at"].isoformat(), kind=r["kind"], amount=r["quantity"], price=r["price_rub"],
                 state=order_state(r), orderId=r["fk_order_id"]) for r in orders])


def identifier(n):
    if type(n) is not int or not 0 < n < 2**63:
        raise ValueError
    return n


async def subscription(db, uid, action, body):
    from config import SHOP_CATALOG
    if action == "sub_add":
        key = body["service"]
        if key not in SHOP_CATALOG and key != "other":
            return INVALID
        renewal = date.fromisoformat(body["renewal"])
        if renewal.isoformat() != body["renewal"] or renewal < date.today():
            return INVALID
        if not await has_card(db, uid):
            return MISSING
        await db.execute("INSERT INTO card_subscriptions(uid,service_key,price_usd,renewal_at) VALUES($1,$2,$3,$4)",
                         uid, key, subscription_price(body["price"]), renewal)
    elif action == "sub_del":
        if not await db.fetchval("DELETE FROM card_subscriptions WHERE uid=$1 AND id=$2 RETURNING id",
                                 uid, identifier(body["id"])):
            return MISSING
    elif action == "sub_remind" and type(body.get("on")) is bool:
        if not await db.fetchval("UPDATE card_subscriptions SET remind=$3 WHERE uid=$1 AND id=$2 RETURNING id",
                                 uid, identifier(body["id"]), body["on"]):
            return MISSING
    else:
        return INVALID
    return dict(ok=True)


async def api(uid, action, body):
    import gift_shop as shop
    if not await shop.card_access(uid):
        return OFF
    db = await shop.get_pool()
    try:
        if action == "my":
            return await mine(db, uid)
        if action == "order":
            return await order(db, uid, str(body["orderId"]))
        if action == "help":
            return dict(ok=True, topics=[dict(key=k, title=t, text=n) for k, (t, n) in TOPICS.items()],
                        supportUrl=support(await support_context(db, uid)))
        if action == "code":
            return await reveal(db, uid, identifier(body["cardId"]))
        if action == "step":
            return await advance(db, uid, identifier(body["cardId"]), body["step"])
        if action.startswith("sub_"):
            return await subscription(db, uid, action, body)
        if action not in ("info", "pay", "quote"):
            return INVALID
        if action != "info":
            kind, n = body["kind"], body["amount"]
            if kind not in KINDS or type(n) is not int or amount(n) != n:
                return INVALID
            if kind == "topup" and not await has_card(db, uid):
                return error("invalid", "Сначала заверши выпуск карты.")
            if action == "pay":
                from uuid import UUID
                UUID(str(body["checkout_id"]))
                if (body.get("method") not in ("coins", "sbp", "card") or type(body.get("expPrice")) is not int
                        or type(body.get("useCoins", False)) is not bool or type(body.get("expCoins", 0)) is not int):
                    return INVALID
    except (ValueError, KeyError, TypeError, OverflowError):
        return INVALID
    cfg = await shop.settings()
    if action == "info":
        from config import is_admin
        try:
            prices = await price_table(cfg)
        except Exception:
            # Владельцу по-прежнему нужны инструкции и история.
            prices = dict(issue=[], topup=[])
        urls = dict(root=ROOT, new=NEW, store=STORE)
        aliases = {v: k for k, v in urls.items()}
        steps = {kind: [dict(key=k, title=GUIDE[k][0], text=GUIDE[k][1], url=aliases[GUIDE[k][2]])
                        for k in keys[1:-1]] for kind, keys in STEPS.items()}
        return dict(ok=True, embeddedPreview=is_admin(uid), texts=texts(cfg), prices=prices, monthly=cfg["cardMonthly"],
                    hasCard=await has_card(db, uid), services=services(cfg), reserve=cfg["cardReserve"],
                    urls=urls, steps=steps, payGuide=INSTRUCTION.splitlines())
    if action == "quote":
        price, *_ = await offer(n, cfg, kind=kind)
        return dict(ok=True, kind=kind, amount=n, price=price, coins=await coins(uid))
    result = await shop.checkout(uid, dict(body, product=PRODUCT, quantity=n))
    if not result["ok"]:
        return result if result["error"] in ("consent", "limit", "stale", "price_changed", "unavailable") else INVALID
    return dict(ok=True, orderId=result["orderId"], url=payment_url(result["url"]) if result["url"] else None,
                rest=result["rest"])


async def remind(pool):
    from config import bot
    from gift_orders import notify
    from gift_shop import settings
    from aiogram.types import InlineKeyboardButton as Button, InlineKeyboardMarkup
    await pool.execute("UPDATE payment_cards SET voucher_encrypted=NULL WHERE activated_at IS NOT NULL "
                       "AND activated_at<=NOW()-INTERVAL '30 days' AND voucher_encrypted IS NOT NULL")
    for row in await pool.fetch("SELECT id,uid,code_messages FROM payment_cards WHERE "
                                "(activated_at IS NOT NULL OR status='revoked') AND cardinality(code_messages)>0"):
        await hide_codes(pool, row["uid"], row["id"], row["code_messages"], bot)
    # Подписки месячные: после даты оплаты переносим напоминание на следующий месяц.
    await pool.execute("UPDATE card_subscriptions SET reminded_at=NULL,renewal_at=(renewal_at+INTERVAL '1 month')::date "
                       "WHERE remind AND renewal_at<CURRENT_DATE")
    cfg = await settings()
    from config import ADMIN_ID
    rows = await pool.fetch(
        "UPDATE card_subscriptions SET reminded_at=NOW() WHERE remind AND reminded_at IS NULL "
        "AND ($1 OR uid=$2) "
        "AND renewal_at>=CURRENT_DATE AND renewal_at<=CURRENT_DATE+INTERVAL '3 days' RETURNING *",
        cfg["cardOn"] == "1" and key_ready(), ADMIN_ID)
    for row in rows:
        uid = row["uid"]
        text = f"{service_name(row['service_key'])} · платёж {row['renewal_at']:%d.%m} на ${row['price_usd']}."
        target = "pc:amounts:topup"
        try:
            n = suggested(row["price_usd"], "topup", cfg)
            text += f" С учётом обслуживания ${cfg['cardMonthly']} и запаса пополни на ${n}."
            target = f"pc:buy:topup:{n}"
            price, *_ = await offer(n, cfg, kind="topup")
            text += f" Цена {price} ₽."
        except Exception:
            text += " Проверь баланс. Уточни сумму и цену перед оплатой."
        keyboard = InlineKeyboardMarkup(inline_keyboard=[
            [Button(text="Пополнить", callback_data=target)],
            [Button(text="Не напоминать", callback_data=f"pc:off:{row['id']}")],
            [Button(text="Главное меню", callback_data="back_main")]])
        if not await notify(uid, text, reply_markup=keyboard):
            logging.warning("Не доставлено напоминание карты, uid=%s", uid)
