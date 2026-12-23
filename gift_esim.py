"""GiftAPI eSIM catalog, installation and package status."""
import asyncio
import base64
import io
import json
import logging
import math
import re
import time
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation

from esim_countries import COUNTRIES, NAMES, REGIONS, flag
from giftapi import GiftError, client

PRODUCTS = ("esim", "esim_topup")
KINDS = {"DATA-ONLY": "data", "DATA-VOICE-SMS": "voice"}
TERMS = {"1-7": (1, 7), "8-15": (8, 15), "16-30": (16, 30), "30+": (31, math.inf)}
_cache = {}
_updated = None
_retry_at = 0
_lock = asyncio.Lock()


def price(cost, rate, markup=10, min_margin=49):
    base = Decimal(str(cost)) * Decimal(str(rate))
    return max(math.ceil(base * (1 + Decimal(str(markup)) / 100)), math.ceil(base) + int(min_margin))


def destination(product):
    a = product.get("attributes") or {}
    if product.get("type") != "esim" or a.get("esim_package_type") not in KINDS:
        return None
    scope = a.get("geo_scope")
    if scope == "country":
        return (a.get("country") or "").upper()
    if scope in ("continent", "global"):
        return REGIONS.get("Global" if scope == "global" else a.get("continent"), (None,))[0]


def _gb(q, unit):
    if q is None or float(q) < 0:
        return None
    return float(q) * {"TB": 1024, "GB": 1, "MB": 1/1024, "KB": 1/1024**2, "B": 1/1024**3}[unit or "GB"]


def parse_catalog(products, prices):
    index = {r["sku_id"]: r for r in prices}
    groups = {}
    for product in products:
        dest = destination(product)
        if not dest:
            continue
        en = product["name"].split(" eSIM")[0]
        kind = KINDS[product["attributes"]["esim_package_type"]]
        for sku in product.get("skus") or []:
            try:
                row = index.get(sku["id"])
                if not row or row.get("currency") != "USD" or not row.get("price") or row["stock"] <= 0:
                    continue
                cost = Decimal(str(row["price"]))
                a = sku["attributes"]
                if not isinstance(a, dict):
                    raise TypeError("attributes")
                days = int(a["esim_validity_days"])
                unlimited = bool(a.get("esim_unlimited"))
                gb = None if unlimited else _gb(a["esim_data_quantity"], a["esim_data_unit"])
                if (days <= 0 or not cost.is_finite() or cost <= 0
                        or (not unlimited and (not gb or not math.isfinite(gb)))):
                    continue
                extra = {}
                key = (gb, days, unlimited)
                if kind == "voice":
                    minutes, sms = str(a.get("esim_voice_minutes")), str(a.get("esim_sms_quantity"))
                    if not (minutes.isdecimal() and sms.isdecimal()):
                        continue
                    extra = dict(minutes=int(minutes), sms=int(sms), extra_info=a.get("esim_extra_info") or "")
                    key += (kind,)
                if key in groups.get(dest, {}) and groups[dest][key]["cost"] <= cost:
                    continue
                countries = a.get("esim_countries") or ([dest] if dest in COUNTRIES else [])
                groups.setdefault(dest, {})[key] = dict(
                    sku=sku["id"], product_id=product["id"], dest=dest, dest_name=NAMES.get(dest, en),
                    en=en, scope=product["attributes"]["geo_scope"], name=sku["name"], cost=cost,
                    gb=gb, days=days, unlimited=unlimited, throttled=bool(a.get("esim_throttled")),
                    countries=countries, country_count=len(countries), connectivity=a.get("esim_connectivity"),
                    networks=a.get("esim_network_coverage") or [], can_renew=bool(a.get("esim_can_renew")),
                    kind=kind, **extra)
            except (KeyError, ValueError, TypeError, InvalidOperation) as exc:
                logging.warning("GiftAPI eSIM: skipping SKU %s (%s)",
                                sku.get("id") if isinstance(sku, dict) else None, exc)
    return {k: sorted(v.values(), key=lambda t: (t["kind"], t["cost"])) for k, v in groups.items()}


async def catalog(refresh=False):
    """refresh=True зовёт фоновый цикл; клиент получает готовый каталог (не старше 2 часов)."""
    global _cache, _updated, _retry_at
    if not refresh and _cache and time.monotonic() < _retry_at + 3600:
        return _cache
    async with _lock:
        if refresh or time.monotonic() >= _retry_at:
            try:
                data = parse_catalog(*await client.esim_catalog())
                if not data:
                    raise GiftError()
            except Exception as exc:
                if not _cache:
                    raise
                logging.warning("GiftAPI eSIM catalog: %s", type(exc).__name__)
                _retry_at = time.monotonic() + 60
            else:
                _cache, _updated = data, datetime.now(timezone.utc)
                _retry_at = time.monotonic() + 3600
        return _cache


def available(plans, cfg, sim=None):
    kind = json.loads(sim["details"]).get("kind", "data") if sim else None
    voice = cfg["esimOn"] == "1" and cfg.get("esimVoiceOn", "1") == "1"
    return [p for p in plans if (voice or p["kind"] == "data") and (not kind or p["kind"] == kind)]


async def storefront(cfg):
    return {dest: visible for dest, plans in (await catalog()).items()
            if (visible := available(plans, cfg))}


def directions(data, query=""):
    def normalize(s):
        return s.casefold().replace("ё", "е").replace("ü", "u")
    query = normalize(query.strip())
    aliases = {"TR": "Turkey", "AE": "Объединённые Арабские Эмираты UAE",
               "US": "Соединённые Штаты Америки USA", "TH": "Тайланд", "GB": "UK"}
    result = []
    for dest, plans in data.items():
        t = plans[0]
        plans = [p for p in plans if p["kind"] == t["kind"]]
        en = next((p["en"] for p in plans if p["en"] != "US-HI"), t["en"])
        if query in normalize(" ".join([dest, t["dest_name"], en, aliases.get(dest, "")])):
            terms = [s for s, (lo, hi) in TERMS.items() if any(lo <= p["days"] <= hi for p in plans)]
            result.append(dict(dest=dest, name=t["dest_name"], en=en, scope=t["scope"],
                               flag=flag(dest), terms=terms))
    return sorted(result, key=lambda d: d["name"])


def filter_days(plans, term):
    if not term:
        return plans
    if term not in TERMS:
        raise ValueError("Выбери срок тарифа.")
    lo, hi = TERMS[term]
    return [p for p in plans if lo <= p["days"] <= hi]


def best(plans):
    # Cheapest of each volume plus a separate unlimited option.
    unique = {}
    for plan in sorted(plans, key=lambda p: p["cost"]):
        unique.setdefault(plan["gb"], plan)
    unlimited = unique.pop(None, None)
    # Drop plans that are worse on every axis: another plan gives at least as many GB
    # for at least as many days and costs no more (e.g. 3 GB/7 d dearer than 5 GB/7 d).
    unique = {gb: p for gb, p in unique.items() if not any(
        o is not p and o["gb"] >= p["gb"] and o["days"] >= p["days"] and o["cost"] <= p["cost"]
        for o in unique.values())}
    return list(unique.values())[:5 if unlimited else 6] + ([unlimited] if unlimited else [])


def retail(t, cfg):
    return price(t["cost"], cfg["rate"], cfg["esim"], cfg["esimMinMargin"])


def public_plan(t, cfg):
    plan = {**{k: v for k, v in t.items() if k not in ("cost", "product_id")},
            "price": retail(t, cfg), "country_names": [NAMES.get(c, c) for c in t["countries"]]}
    if t["kind"] == "voice":
        info = t["extra_info"]
        plan["notice"] = (("Номер: французский +33. " if "+33" in info else "") +
                          ("Без подтверждения личности работает 31 день; чтобы сохранить номер дольше, "
                           "оператор попросит пройти верификацию." if "KYC" in info.upper() else
                           "Чтобы сохранить номер, оператор может попросить подтвердить личность."))
    return plan


async def diagnostics(cfg, dest="TR"):
    data = await storefront(cfg)
    dest = dest.strip().upper()
    lines = [f"eSIM · {len(data)} направлений · {sum(map(len, data.values()))} тарифов",
             f"Обновлено {_updated:%d.%m.%Y %H:%M UTC}", NAMES.get(dest, dest)]
    for t in data.get(dest, [])[:3]:
        lines.append(f"{t['name']} · {t['cost']} $ → {retail(t, cfg)} ₽")
    if dest not in data:
        lines.append("Нет доступных тарифов.")
    return "\n".join(lines)


def qr_png(text):
    import segno
    out = io.BytesIO()
    segno.make_qr(text).save(out, kind="png", scale=8)
    return out.getvalue()


def delivery(items, sku):
    for item in items:
        if (item.get("sku_id") != sku or item.get("status") != "completed"
                or item.get("refunded_amount") or item.get("quantity", 1) != 1):
            continue
        for sim in item.get("delivery_data") or []:
            if isinstance(sim, dict) and re.fullmatch("[0-9]+", str(sim.get("iccid"))):
                return sim
    return None


def _date(s):
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(s)
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except (ValueError, TypeError):
        return None


def parse_status(data):
    sim = data["sim"]
    groups = {k: [{key: value for key, value in p.items() if key != "sim"} for p in data.get(k) or []]
              for k in ("in_use_packages", "assigned_packages", "completed_packages", "revoked_packages")}
    active = groups["in_use_packages"]
    assigned = groups["assigned_packages"]
    ended = not active and not assigned and bool(groups["completed_packages"] or groups["revoked_packages"])
    status = ("active" if active else "ended" if ended else
              "installed" if str(sim.get("status")).lower() == "installed" else "released")
    packages = active or assigned
    unlimited = any(p.get("unlimited") or -1 in (p.get("initial_data_quantity"), p.get("rem_data_quantity"))
                    for p in packages)

    def usage(key):
        def value(obj):
            return _gb(obj.get(key + "_data_quantity"), obj.get(key + "_data_unit"))
        if unlimited:
            return None
        amounts = [value(p) for p in packages]
        if amounts and None not in amounts:
            return sum(amounts)
        return value(data.get("overall_usage") or {})

    expiry = min(filter(None, (_date(p.get("date_expiry")) for p in active)), default=None)
    details = dict(**groups, coverage=data.get("coverage") or [], unlimited=unlimited,
                   sim_status=sim.get("status"), policy=sim.get("policy"),
                   extra_info=sim.get("extra_info") or data.get("extra_info"))
    return dict(status=status, rem_gb=0 if ended else usage("rem"), total_gb=usage("initial"),
                expires_at=expiry, details=details)


async def issue(conn, row, sim):
    f = json.loads(row["fields_json"])
    details = {"unlimited": f["unlimited"], "kind": f.get("kind", "data")}
    if details["kind"] == "voice" and sim.get("number"):
        details["number"] = sim["number"]
    logging.info("GiftAPI eSIM %s: QR=%s, link=%s", row["fk_order_id"],
                 bool(sim.get("qr_code_text")), bool(sim.get("universal_link")))
    return await conn.fetchrow(
        "INSERT INTO giftapi_esims(uid,order_id,iccid,dest,sku_name,qr_code_text,smdp,matching_id,"
        "universal_link,android_universal_link,can_renew,status,rem_gb,total_gb,details) "
        "VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13,$13,$14) RETURNING *",
        row["user_id"], row["fk_order_id"], str(sim["iccid"]), f["dest"], f.get("name", row["sku_id"]),
        sim["qr_code_text"], sim["smdp_address"], sim["matching_id"], sim.get("universal_link"),
        sim.get("android_universal_link"), sim.get("can_renew", f.get("can_renew")) is True,
        "installed" if str(sim.get("status")).lower() == "installed" else "released", f["gb"],
        json.dumps(details))


async def refresh(pool, row):
    if row["status"] == "updating":
        # A different worker may have handled the top-up.
        await client.invalidate_esim_status(row["iccid"])
    data = await client.esim_status(row["iccid"])
    state = parse_status(data)
    sim = data["sim"]
    previous = json.loads(row["details"])
    if previous.get("kind") == "voice":
        state["details"].update(kind="voice", number=sim.get("number") or previous.get("number"))
    updated = await pool.fetchrow(
        "UPDATE giftapi_esims SET status=$3,rem_gb=$4,total_gb=$5,expires_at=$6,details=$7,"
        "can_renew=COALESCE($8,can_renew),universal_link=COALESCE($9,universal_link),"
        "android_universal_link=COALESCE($10,android_universal_link),last_checked_at=NOW() "
        "WHERE uid=$1 AND id=$2 AND status=$11 AND status<>'revoked' RETURNING *",
        row["uid"], row["id"], state["status"],
        state["rem_gb"], state["total_gb"], state["expires_at"], json.dumps(state["details"]),
        sim.get("can_renew"), sim.get("universal_link") or None, sim.get("android_universal_link") or None,
        row["status"])
    return updated or await owned(pool, row["uid"], row["id"])


async def owned(pool, uid, sim_id):
    if type(sim_id) is int and 0 < sim_id < 2**63:
        row = await pool.fetchrow("SELECT * FROM giftapi_esims WHERE uid=$1 AND id=$2 AND status<>'revoked'",
                                  uid, sim_id)
        if row and row["uid"] == uid and row.get("status") != "revoked":
            return row
    raise ValueError("eSIM не найдена.")


async def renewable(pool, uid, sim_id):
    row = await owned(pool, uid, sim_id)
    if row["can_renew"]:
        row = await refresh(pool, row)
    if not row["can_renew"]:
        raise ValueError("Эту eSIM нельзя пополнить. Выбери новую eSIM.")
    return row


def summary(row):
    expiry = row["expires_at"]
    details = json.loads(row["details"])
    return dict(id=row["id"], orderId=row["order_id"], dest=row["dest"], flag=flag(row["dest"]),
                dest_name=NAMES.get(row["dest"], row["dest"]), name=row["sku_name"], status=row["status"],
                can_renew=row["can_renew"], rem_gb=row["rem_gb"], total_gb=row["total_gb"],
                unlimited=details.get("unlimited", False), kind=details.get("kind") or "data",
                number=details.get("number") if row["status"] != "revoked" else None,
                expires_at=expiry.isoformat() if expiry else None,
                days_left=max(0, math.ceil((expiry-datetime.now(timezone.utc))/timedelta(days=1))) if expiry else None)


def card(row):
    if row["status"] == "revoked":
        raise ValueError("eSIM отменена.")
    qr = base64.b64encode(qr_png(row["qr_code_text"])).decode("ascii")
    return {**summary(row), **json.loads(row["details"]), "qr": "data:image/png;base64," + qr,
            "smdp_address": row["smdp"],
            **{k: row[k] for k in ("iccid", "smdp", "matching_id", "qr_code_text",
                                    "universal_link", "android_universal_link")}}


async def admin_list(db, oid):
    rows = await db.fetch(
        "SELECT e.iccid,e.status FROM giftapi_orders g JOIN giftapi_esims e ON e.uid=g.user_id "
        "AND (e.order_id=g.fk_order_id OR (g.product='esim_topup' AND e.id::text=g.fields_json->>'esim_id')) "
        "WHERE g.fk_order_id=$1", oid)
    return [dict(r) for r in rows]


def events(row, now):
    details = json.loads(row["details"])
    active = details.get("in_use_packages") or []
    packages = active or details.get("completed_packages") or []
    if not packages:
        return {}
    # Keep the same key across the transition from in-use to completed.
    key = max(packages, key=lambda p: p.get("date_created") or "").get("id") or str(row["id"])
    rem, total = row["rem_gb"], row["total_gb"]
    if row["status"] == "ended" or (active and rem == 0 and not details.get("unlimited")):
        return {key + ":empty": "Пакет eSIM закончился."}
    result = {}
    if active and total and rem is not None and 0 < rem <= total / 10:
        result[key + ":low"] = "Осталось не больше 10 % трафика."
    if active and row["expires_at"] and row["expires_at"] <= now + timedelta(days=1):
        result[key + ":day"] = "До конца действия пакета осталось не больше суток."
    return result


async def send_events(pool, row):
    from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, WebAppInfo
    from config import WEBAPP_BASE_URL, webapp_url
    from gift_orders import notify

    flags = json.loads(row["notified_flags"])
    for key, message in events(row, datetime.now(timezone.utc)).items():
        if key in flags:
            continue
        markup = None
        if WEBAPP_BASE_URL:
            url = webapp_url("/webapp/shop", svc="esim", tab="my", esim_id=row["id"])
            button = InlineKeyboardButton(text="Докупить трафик" if row["can_renew"] else "Мои eSIM",
                                          web_app=WebAppInfo(url=url))
            markup = InlineKeyboardMarkup(inline_keyboard=[[button]])
        if not await pool.fetchval(
                "UPDATE giftapi_esims SET notified_flags=notified_flags || jsonb_build_object($2::text,true) "
                "WHERE id=$1 AND NOT (notified_flags ? $2::text) RETURNING id", row["id"], key):
            continue
        text = f"🌍 eSIM · {NAMES.get(row['dest'], row['dest'])} · …{row['iccid'][-6:]}\n{message}"
        if not await notify(row["uid"], text, reply_markup=markup):
            await pool.execute("UPDATE giftapi_esims SET notified_flags=notified_flags - $2::text WHERE id=$1",
                               row["id"], key)


async def check_esims(pool, notify_enabled):
    # The supplier may still report 'ended' briefly after a successful top-up.
    rows = await pool.fetch(
        "SELECT * FROM (SELECT e.id,e.uid,e.iccid,e.status,e.last_checked_at,"
        "jsonb_build_object('kind',e.details->'kind','number',e.details->'number') AS details,"
        "e.status='ended' AND EXISTS (SELECT 1 FROM giftapi_orders g "
        "WHERE g.product='esim_topup' AND g.user_id=e.uid AND g.fields_json->>'esim_id'=e.id::text "
        "AND g.status='completed' AND (e.last_checked_at IS NULL OR g.completed_at>e.last_checked_at "
        "OR g.completed_at>NOW()-INTERVAL '1 day')) AS topped_up "
        "FROM giftapi_esims e WHERE e.status<>'revoked') sims "
        "WHERE status<>'ended' OR topped_up OR last_checked_at>NOW()-INTERVAL '1 day' "
        "ORDER BY last_checked_at NULLS FIRST")
    for row in rows:
        try:
            if row["status"] != "ended" or row["topped_up"]:
                current = await refresh(pool, row)
            elif notify_enabled:
                current = await owned(pool, row["uid"], row["id"])
            if notify_enabled:
                await send_events(pool, current)
        except Exception as exc:
            logging.warning("GiftAPI eSIM check %s: %s", row["id"], type(exc).__name__)
