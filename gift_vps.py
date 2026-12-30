"""Astra VPS storefront, private access data and management."""
import asyncio
import json
import logging
import time
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_CEILING
from urllib.parse import parse_qs, urlsplit
from uuid import UUID

from aiohttp import web

import service_faq
from astravps import AstraError, client, signature
from db import get_pool

PRODUCTS = ("vps", "vps_renew", "vps_addon")
ADDONS = {"upgrade": "Апгрейд CPU и RAM", "change-ip": "Смена IPv4", "add-ip": "Дополнительный IPv4",
          "backups": "Резервные копии", "ipv6/add": "Подключение IPv6", "ipv6/change": "Смена подсети IPv6"}
WARNINGS = {"restore": "Поддержка заменит содержимое основного диска данными копии. Продолжить?",
            "backups/off": "Отключить ежедневные копии со следующего продления? Старые копии хранятся ограниченное время.",
            "ipv6/delete": "Удалить подсеть IPv6? Автоматическая выдача больше не сработает."}
_quotes = {}
MONTHS = {"1m": 1, "3m": 3, "6m": 6, "1y": 12}
RESOURCES = ("cpu", "ram", "disk")
LOCATIONS = ("nl", "de", "ee", "pl", "cz", "ch", "se", "ru")
ACTIONS = ("start", "stop", "reboot", "reinstall", "password", "rename", "vnc", "delete")
POWER = {"start": "starting", "stop": "stopping", "reboot": "rebooting"}
TRANSITIONS = {"starting": "Включается…", "stopping": "Выключается…",
               "rebooting": "Перезагружается…", "restarting": "Перезагружается…"}
POWER_TARGET = {"starting": "running", "stopping": "stopped", "restarting": "running"}
POWER_SECONDS = 45
POWER_TIMEOUT = "Изменение питания не подтверждено. Обнови статус сервера."
NETWORK_PENDING = ("queued", "running", "retry", "pending")
_cache = None
_lock = asyncio.Lock()


def price(kopecks, markup=10):
    if type(kopecks) is not int or kopecks <= 0:
        raise AstraError()
    amount = kopecks * (100 + Decimal(str(markup))) / 10000
    return int(amount.to_integral_value(rounding=ROUND_CEILING))


async def catalog():
    global _cache
    async with _lock:
        if not _cache or _cache[0] <= time.monotonic():
            data = await client.catalog()
            if not data.get("os_list"):
                data["os_list"] = (await client.os())["os_list"]
            _cache = time.monotonic() + 600, data
        return _cache[1]


def images(data, plan):
    return [dict(key=o["key"], label=o["label"]) for o in data["os_list"]
            if o["key"] in data["os"] and all(plan[k] >= ((o.get("minimum_resources") or {}).get(k) or 0)
                                               for k in RESOURCES)]


def storefront(data, cfg):
    locations = []
    for loc in data["locations"]:
        code = loc["code"]
        if not loc["available"] or code not in LOCATIONS:
            continue
        plans = []
        for preset in data["presets"]:
            if code not in preset["price_month_rub"]:
                continue
            monthly = int(Decimal(str(preset["price_month_rub"][code])) * 100)
            plans.append(dict(idx=preset["idx"], images=images(data, preset),
                              price=price(monthly, cfg["vps"]), **{k: preset[k] for k in RESOURCES}))
        if not plans:
            continue
        plans.sort(key=lambda p: p["price"])
        popular = ([int(x) for x in cfg["vpsPopular"].split(",")] if cfg["vpsPopular"] else
                   [plans[round(i * (len(plans)-1) / 4)]["idx"] for i in range(5)])
        for p in plans:
            p["popular"] = p["idx"] in popular
        plans.sort(key=lambda p: popular.index(p["idx"]) if p["popular"] else 5)
        locations.append(dict(code=code, name=loc["name"], plans=plans))
    return dict(locations=locations, periods=[p for p in MONTHS if p in data["periods"]])


async def owned(db, uid, sid, *, lock=False):
    if type(sid) is not int or not 0 < sid < 2**63:
        raise ValueError("Сервер не найден.")
    row = await db.fetchrow("SELECT * FROM astravps_servers WHERE uid=$1 AND server_id=$2 "
                            "AND status NOT IN ('deleted','pending_delete','refunded')" +
                            (" FOR UPDATE" if lock else ""), uid, sid)
    if not row or row["uid"] != uid or row["server_id"] != sid:
        raise ValueError("Сервер не найден.")
    if (row.get("power_status") in TRANSITIONS and row.get("refresh_at")
            and row["refresh_at"] <= datetime.now(timezone.utc)):
        if lock:
            # A later write may repurpose refresh_at for a different operation.
            await db.execute("UPDATE astravps_servers SET power_status=NULL WHERE server_id=$1", sid)
        return dict(row, expired_power=row["power_status"], power_status=None)
    return row


async def pending_server_order(db, uid, sid):
    return await db.fetchval(
        "SELECT g.checkout_id FROM giftapi_orders g JOIN fk_orders f ON f.order_id=g.fk_order_id "
        "WHERE g.user_id=$1 AND g.product IN ('vps_renew','vps_addon') AND g.fields_json->>'server_id'=$2 "
        "AND g.status NOT IN ('completed','refunded','cancelled') AND f.status IN ('paid','pending') "
        "ORDER BY g.id LIMIT 1", uid, str(sid))


def product(body):
    if "addon" in body:
        return "vps_addon"
    return "vps_renew" if body.get("server_id") is not None else "vps"


async def quote_cost(spec, *, cached=False):
    key = json.dumps(spec, sort_keys=True)
    if cached and key in _quotes and _quotes[key][0] > time.monotonic():
        return _quotes[key][1]
    cost = (await client.quote(spec)).get("total_kopecks")
    if type(cost) is not int or cost <= 0:
        raise AstraError()
    if len(_quotes) >= 1024:
        _quotes.pop(next(iter(_quotes)))
    _quotes[key] = time.monotonic() + 90, cost
    return cost


async def renewal_unit(sid):
    # /renew only supports one month. Include all subscriptions in each charge.
    data = await client.option(sid, "extra-ipv4")
    unit = ((data.get("renewal_quotes") or {}).get("1m") or {}).get("total_kopecks")
    if type(unit) is not int or unit <= 0:
        raise ValueError("Не удалось проверить стоимость продления с опциями. Попробуй позже.")
    return unit


def backups_available(data):
    return ((data.get("checkout_addons") or {}).get("backups") or {}).get("available") is True


async def addon_offer(pool, uid, body, cfg):
    sid, addon = body.get("server_id"), body.get("addon")
    row = await owned(pool, uid, sid)
    if row["status"] != "active" or not isinstance(addon, str) or addon not in ADDONS:
        raise ValueError("Опция недоступна.")
    args = None
    if addon == "upgrade":
        args = {k: body.get(k) for k in ("cpu", "ram")}
        if ("disk" in body or any(type(n) is not int or not row[k] <= n < 2**31 for k, n in args.items())
                or all(row[k] == n for k, n in args.items()) or not row["expires_at"]):
            raise ValueError("Увеличь CPU или RAM. Диск остаётся прежним.")
        spec = {k: row[k] for k in (*RESOURCES, "os", "location")}
        # Preset disks can be outside the configurator grid. Keep the same
        # disk in both quotes so only the CPU/RAM delta is billed.
        disk = ((await catalog()).get("configurator") or {}).get("disk") or {}
        step = disk.get("step") or 10
        spec["disk"] = max(disk.get("min") or 20, (row["disk"] + step - 1) // step * step)
        spec["period"] = "1m"
        before, after = await asyncio.gather(quote_cost(spec), quote_cost(dict(spec, **args)))
        # No upgrade quote in v1. Prorate the monthly delta to the second.
        remaining = int((row["expires_at"] - datetime.now(timezone.utc)).total_seconds())
        if remaining <= 0 or after <= before:
            raise ValueError("Не удалось рассчитать доплату. Проверь срок и конфигурацию.")
        month = 30 * 86400
        cost = ((after - before) * remaining + month - 1) // month
    elif addon == "backups":
        if not backups_available(await catalog()):
            raise ValueError("Подключение копий временно недоступно.")
        data = await client.option(sid, "backups")
        if data.get("status") != "disabled":
            raise ValueError("Проверь статус резервного копирования.")
        args = {k: data.get(k) for k in ("expected_total_kopecks", "period_end")}
        if any(type(n) is not int or n <= 0 for n in args.values()):
            raise AstraError()
        cost = args["expected_total_kopecks"]
    elif addon.startswith("ipv6/"):
        result = await client.option(sid, "ipv6")
        net = result.get("ipv6") or {}
        if row.get("ipv6_delete_id") or (result.get("operation") or {}).get("status") in (*NETWORK_PENDING, "paused"):
            raise AstraError(409, "operation_in_progress")
        if (net.get("read_status") != "current" or row["location"] == "ru"
                or bool(net.get("subnet")) != (addon == "ipv6/change")):
            raise ValueError("Обнови данные IPv6 перед оплатой.")
        rub = net.get(addon.split("/")[1] + "_price_rub", 10)
        if type(rub) is not int:
            raise AstraError()
        cost = rub * 100
    else:
        cost = 10000
        if addon == "change-ip":
            if not row["ip"] or body.get("expected_ip") != row["ip"]:
                raise ValueError("Обнови IP сервера перед оплатой.")
            args = dict(expected_ip=row["ip"])
        else:
            args = dict(billing="monthly")
    fields = {k: row[k] for k in ("server_id", "os", *RESOURCES)}
    fields.update(addon=addon, args=args, cost_kopecks=cost)
    if addon == "upgrade":
        fields["expires_at"] = row["expires_at"].isoformat()
    return fields, price(cost, cfg["vps"])


async def _pricing(pool, request):
    try:
        return await request
    except AstraError as exc:
        exc.before_payment = True
        if exc.status == 402 and exc.code == "insufficient_balance":
            from vps_orders import notify_low_balance
            try:
                await notify_low_balance(pool)
            except Exception as error:
                logging.warning("Astra VPS balance alert failed: %s", type(error).__name__)
        raise


async def offer(pool, uid, body, cfg, *, cached=False):
    return await _pricing(pool, _offer(pool, uid, body, cfg, cached=cached))


async def _offer(pool, uid, body, cfg, *, cached):
    if body.get("product") == "vps_addon":
        return await addon_offer(pool, uid, body, cfg)
    period = body.get("period")
    renew = body.get("product") == "vps_renew"
    if renew:
        plan = await owned(pool, uid, body.get("server_id"))
        if plan["status"] == "provisioning":
            raise ValueError("Дождись создания сервера.")
        location, system = plan["location"], plan["os"]
    else:
        location, system = body.get("location"), body.get("os")
        data = await catalog()
        if location not in LOCATIONS or not any(l["code"] == location and l["available"] for l in data["locations"]):
            raise ValueError("Локация недоступна.")
        idx = body.get("idx")
        plan = next((p for p in data["presets"] if type(idx) is int and p["idx"] == idx
                     and location in p["price_month_rub"]), None)
        if not plan or period not in data["periods"]:
            raise ValueError("Тариф недоступен.")
        if system not in [o["key"] for o in images(data, plan)]:
            raise AstraError(400, "invalid_os")
    if not isinstance(period, str) or period not in MONTHS:
        raise ValueError("Выбери срок аренды.")
    # /renew only documents a single month. Never sell a discounted annual
    # create quote for twelve independent monthly charges.
    spec = dict(idx=plan["idx"], location=location, os=system, period=period)
    if not renew and body.get("backups") is True:
        if not backups_available(data):
            raise ValueError("Резервные копии временно недоступны.")
        spec["addons"] = {"backups": True}
    unit = await renewal_unit(plan["server_id"]) if renew else await quote_cost(spec, cached=cached)
    cost = unit * (MONTHS[period] if renew else 1)
    fields = dict(spec, cost_kopecks=cost)
    fields.update({k: plan[k] for k in RESOURCES})
    if renew:
        fields["server_id"] = plan["server_id"]
        fields["expected_total_kopecks"] = unit
    return fields, price(cost, cfg["vps"])


def summary(row):
    result = {k: row[k] for k in ("server_id", "name", "location", "idx", "os", "status", "power_status",
                                   "ip", "period", *RESOURCES)}
    result["expires_at"] = row["expires_at"].isoformat() if row["expires_at"] else None
    fup = json.loads(row["fup"] or "null") or {}
    result["limit"] = fup.get("limit_mbit") if fup.get("limited") else None
    return result


async def record(conn, sid, action, oid=None):
    await conn.execute("INSERT INTO astravps_actions(server_id,action,order_id) VALUES($1,$2,$3)", sid, action, oid)


def observed_power(data, row=None):
    power = None if data.get("power_status_available") is False else data.get("power_status")
    if power not in ("running", "stopped"):
        power = None
    # Keep the expired command for stale observation checks and timeout reporting only.
    pending = (row.get("power_status") or row.get("expired_power")) if row else None
    if pending not in TRANSITIONS or data.get("status", "active") != "active":
        return power, None
    deadline = row.get("refresh_at")
    observed = data.get("power_observed_at")
    if observed and deadline:
        try:
            stamp = (float(observed) if isinstance(observed, (int, float)) or str(observed).isdigit()
                     else datetime.fromisoformat(observed).timestamp())
            if stamp < deadline.timestamp() - POWER_SECONDS:
                power = None
        except (TypeError, ValueError, OverflowError):
            power = None
    # operation_status describes creation. A running snapshot alone cannot prove a reboot.
    if pending == "rebooting" and power == "stopped":
        pending = "restarting"
    target = POWER_TARGET.get(pending)
    if not deadline or deadline <= datetime.now(timezone.utc) or (power and power == target):
        return power, None
    return pending, deadline


async def save_server(conn, sid, data, row=None):
    access = data.get("access") or {}
    expiry = data.get("expires_at")
    power, deadline = observed_power(data, row)
    # Only the fulfillment transaction may release an unfinished creation.
    # A webhook can see active before access data or operation completion.
    return await conn.fetchrow(
        "UPDATE astravps_servers s SET status=CASE WHEN s.status='provisioning' AND EXISTS ("
        "SELECT 1 FROM giftapi_orders g WHERE g.fk_order_id=s.order_id AND g.status<>'completed') "
        "THEN s.status ELSE COALESCE($2,s.status) END, ip=COALESCE($3,ip), "
        "expires_at=COALESCE($4,expires_at), name=COALESCE($5,name), os=COALESCE($6,os), "
        "protocol=COALESCE($7,protocol), port=COALESCE($8,port), login=COALESCE($9,login), "
        "password=COALESCE($10,password), power_status=$11, fup=COALESCE($12::jsonb,fup), refresh_at=$15, "
        "cpu=COALESCE($13,cpu), ram=COALESCE($14,ram) "
        "WHERE server_id=$1 AND status NOT IN ('deleted','pending_delete','refunded') RETURNING *",
        sid, data.get("status"), data.get("ip"), datetime.fromisoformat(expiry) if expiry else None,
        data.get("name"), (data.get("spec") or {}).get("os"), access.get("protocol"), access.get("port"),
        access.get("login") or data.get("login"), data.get("password") or data.get("root_password"), power,
        json.dumps(data["fup"]) if data.get("fup") is not None else None,
        (data.get("spec") or {}).get("cpu"), (data.get("spec") or {}).get("ram"), deadline)


def vnc_link(data):
    # Never interpret a server name, password or status URL as the console link.
    candidates = [data.get(k) for k in ("url", "link", "vnc", "vnc_url", "vnc_link", "console_url")]
    if isinstance(data.get("vnc"), dict):
        candidates.append(data["vnc"].get("url"))
    urls = []
    for value in candidates:
        if not isinstance(value, str) or not value.startswith("https://"):
            continue
        try:
            parsed = urlsplit(value)
            if (parsed.hostname and parsed.username is None and parsed.password is None
                    and "\\" not in value and not any(c.isspace() or not c.isprintable() for c in value)
                    and parsed.port != 0):
                urls.append(value)
        except ValueError:
            continue
    if len(urls) != 1:
        raise ValueError("Ссылка на консоль пока недоступна.")
    return urls[0]


async def manage(pool, uid, action, body):
    sid = body.get("server_id")
    async with pool.acquire() as conn, conn.transaction():
        row = await owned(conn, uid, sid, lock=True)
        if action == "status":
            updated = await save_server(conn, sid, await client.server(sid), row)
            previous = row["power_status"] or row.get("expired_power")
            if previous in TRANSITIONS and updated["power_status"] not in TRANSITIONS:
                target = POWER_TARGET.get(previous)
                if not target or updated["power_status"] != target:
                    return dict(updated, power_timeout=True)
            return updated
        if action not in ACTIONS or row["status"] == "provisioning":
            raise ValueError("Действие недоступно.")
        if row["power_status"] in TRANSITIONS and action != "vnc":
            raise AstraError(409, "operation_in_progress")
        if action in POWER:
            expected = "stopped" if action == "start" else "running"
            # Unknown power (panel did not confirm) must not lock the buttons forever.
            if row["status"] != "active" or row["power_status"] not in (expected, None):
                raise ValueError("Обнови состояние питания сервера.")
        if action in ("password", "reinstall", "delete") and body.get("confirm") is not True:
            raise ValueError("Подтверди удаление данных.")
        if action in ("reinstall", "delete", "password") and await pending_server_order(conn, uid, sid):
            raise ValueError("Сначала заверши текущий заказ VPS.")
        args = None
        if action == "rename":
            name = body.get("name")
            if not isinstance(name, str) or not 2 <= len(name.strip()) <= 60:
                raise ValueError("Введи название от 2 до 60 символов.")
            args = {"name": name.strip()}
        if action == "reinstall":
            if body.get("os") not in [o["key"] for o in images(await catalog(), row)]:
                raise AstraError(400, "invalid_os")
            args = {"os": body["os"]}
        if action == "delete":
            if body.get("no_refund") is not True:
                raise ValueError("Подтверди удаление без возврата денег.")
            result = await client.delete(sid)
            return await mark_deleted(conn, sid, result)
        data = await client.action(sid, action, args)
        await record(conn, sid, action)
        if action == "vnc":
            details = data["vnc"] if isinstance(data.get("vnc"), dict) else data
            ttl = details.get("expires_in", 600)
            if type(ttl) is not int or ttl <= 0:
                raise ValueError("Ссылка на консоль устарела. Запроси новую.")
            return dict(ok=True, url=vnc_link(data), expires_in=ttl)
        if action in POWER:
            # The row lock serializes presses across chat and Mini App. Keep the
            # deadline for the background refresh if the user leaves the card.
            return await conn.fetchrow(
                "UPDATE astravps_servers SET power_status=$2,refresh_at=$3 WHERE server_id=$1 RETURNING *",
                sid, POWER[action], datetime.now(timezone.utc) + timedelta(seconds=POWER_SECONDS))
        if action in ("password", "reinstall"):
            credentials = data.get("server") or data
            access = credentials.get("access") or {}
            return await conn.fetchrow(
                "UPDATE astravps_servers SET password=$2,login=$3,protocol=$4,port=$5,os=COALESCE($6,os),"
                "refresh_at=NOW()+INTERVAL '5 seconds' WHERE server_id=$1 RETURNING *", sid,
                credentials.get("password") or credentials.get("root_password"),
                access.get("login") or credentials.get("login"), access.get("protocol"), access.get("port"),
                (args or {}).get("os"))
        return await conn.fetchrow(
            "UPDATE astravps_servers SET refresh_at=NOW()+INTERVAL '5 seconds', "
            "name=$2 WHERE server_id=$1 RETURNING *", sid, args["name"])


async def mark_deleted(conn, sid, result):
    pending = result.get("pending") or result.get("cancellation_status") == "pending_delete"
    status = "pending_delete" if pending else "deleted"
    await record(conn, sid, status)
    return await conn.fetchrow("UPDATE astravps_servers SET status=$2,password=NULL,"
                               "refresh_at=CASE WHEN $2='pending_delete' THEN NOW()+INTERVAL '1 minute' END "
                               "WHERE server_id=$1 RETURNING *", sid, status)


def ready_copies(data):
    result = []
    for item in data.get("copies") or []:
        key = "backup_id" if item.get("backup_id") is not None else "created_at"
        value = item.get(key)
        if type(value) in (str, int) and value:
            result.append(dict(ref={key: value}, label=str(item.get("created_at") or value)))
    return result


async def options(pool, uid, action, body, cfg):
    sid = body.get("server_id")
    if action not in WARNINGS:
        row = await owned(pool, uid, sid)
        if action == "ipv4":
            data = await client.server(sid)
            ips = [ip.get("ip") if isinstance(ip, dict) else ip for ip in data.get("extra_ips") or []]
            return dict(ok=True, ip=data.get("ip"), extra=[ip for ip in ips if isinstance(ip, str)],
                        price=price(10000, cfg["vps"]))
        if action == "ipv6":
            deletion = None
            if row.get("ipv6_delete_id"):
                result = await client.option_status(sid, "ipv6", operation_id=row["ipv6_delete_id"])
                op = result.get("operation") or result
                if (str(op.get("id", row["ipv6_delete_id"])) != row["ipv6_delete_id"]
                        or op.get("service_id", sid) != sid):
                    raise AstraError()
                deletion = op.get("status") or "pending"
                if deletion not in ("completed", "cancelled"):
                    return dict(ok=True, current=False, available=False, addresses=[], subnet=None,
                                deletion=deletion, operation=deletion, pending=deletion in NETWORK_PENDING,
                                retry=result.get("retry_after", 3))
                await pool.execute("UPDATE astravps_servers SET ipv6_delete_id=NULL WHERE server_id=$1 "
                                   "AND ipv6_delete_id=$2", sid, row["ipv6_delete_id"])
            result = await client.option(sid, "ipv6")
            data = result.get("ipv6") or {}
            current = data.get("read_status") == "current"
            operation = (result.get("operation") or {}).get("status") or deletion
            return dict(ok=True, current=current, subnet=data.get("subnet") if current else None,
                        addresses=(data.get("addresses") or []) if current else [], deletion=deletion,
                        operation=operation, pending=operation in NETWORK_PENDING, retry=result.get("retry_after", 3),
                        available=current and row["location"] != "ru" and operation not in (*NETWORK_PENDING, "paused"))
        if action == "copies":
            copies = ready_copies(await client.option(sid, "backups/copies"))
            return dict(ok=True, copies=copies)
        data = await client.option(sid, "backups")
        restore = None
        if row.get("restore_url"):
            try:
                result = await client.operation(row["restore_url"], sid=sid)
                restore = (result.get("request") or result).get("status")
            except AstraError:
                # A missing or expired support request must not hide the subscription.
                restore = "Статус временно недоступен"
        status = data.get("status")
        cost, end = data.get("expected_total_kopecks"), data.get("period_end")
        quoted = type(cost) is int and cost > 0 and type(end) is int and end > 0
        available = status == "disabled" and quoted and backups_available(await catalog())
        return dict(ok=True, status=status, available=available, restore=restore,
                    monthly=price(data.get("monthly_kopecks", 9900), cfg["vps"]),
                    first=price(cost, cfg["vps"]) if available else None, period_end=end if available else None,
                    retention=data.get("retention_count") or 7, pending=status in ("pending", "submitting"),
                    retry=data.get("retry_after", 3))
    if body.get("confirm") is not True:
        raise ValueError("Нужно подтверждение.")
    try:
        key = "vp-" + UUID(str(body.get("request_id"))).hex
    except ValueError:
        raise ValueError("Подтверждение устарело.") from None
    async with pool.acquire() as conn, conn.transaction():
        row = await owned(conn, uid, sid, lock=True)
        if row["status"] != "active" or await pending_server_order(conn, uid, sid):
            raise ValueError("Дождись завершения текущей операции.")
        if action == "ipv6/delete" and row.get("ipv6_delete_id"):
            raise AstraError(409, "operation_in_progress")
        if action == "restore":
            ref = body.get("ref")
            copies = ready_copies(await client.option(sid, "backups/copies"))
            ref = next((c["ref"] for c in copies if c["ref"] == ref), None)
            if not ref:
                raise ValueError("Копия недоступна.")
            data = await client.change(sid, "backups/restore-requests", key, dict(ref, confirm=True))
            if data.get("status_url"):
                await conn.execute("UPDATE astravps_servers SET restore_url=$2 WHERE server_id=$1",
                                   sid, data["status_url"])
        else:
            data = await client.change(sid, action, key)
            if action == "ipv6/delete":
                op_id = (data.get("operation") or {}).get("id") or data.get("operation_id")
                if not op_id and data.get("status_url"):
                    op_id = parse_qs(urlsplit(data["status_url"]).query).get("operation_id", [None])[0]
                if op_id:
                    await conn.execute("UPDATE astravps_servers SET ipv6_delete_id=$2 WHERE server_id=$1",
                                       sid, str(op_id))
        await record(conn, sid, action, key)
        return dict(ok=True, status=(data.get("operation") or data).get("status"),
                    retry=data.get("retry_after", 3))


async def api(uid, action, body):
    import gift_shop
    cfg = await gift_shop.settings()
    if not await gift_shop.enabled("vps", cfg):
        raise ValueError("Услуга VPS выключена.")
    pool = await get_pool()
    sid = body.get("server_id")
    if action == "catalog":
        data = await _pricing(pool, catalog())
        return dict(ok=True, backups=backups_available(data), faq=service_faq.public(service_faq.VPS),
                    **storefront(data, cfg))
    if action == "order":
        order = await pool.fetchrow(
            "SELECT g.status,COALESCE(s.server_id,(g.fields_json->>'server_id')::bigint) AS server_id,"
            "g.delivery_json->>'status' AS operation,g.error_msg,g.refund_json FROM giftapi_orders g LEFT JOIN astravps_servers s ON s.order_id=g.fk_order_id "
            "WHERE g.user_id=$1 AND g.fk_order_id=$2 AND g.product IN ('vps','vps_renew','vps_addon')", uid, body.get("orderId"))
        if not order:
            raise ValueError("Заказ не найден.")
        return dict(ok=True, status=order["status"], server_id=order["server_id"], operation=order["operation"],
                    msg=order["error_msg"] if order["status"] == "refunded" else None,
                    coins=json.loads(order["refund_json"] or "{}").get("coins"))
    if action == "my":
        rows = await pool.fetch("SELECT * FROM astravps_servers WHERE uid=$1 AND status NOT IN "
                                "('deleted','pending_delete','refunded') ORDER BY server_id DESC", uid)
        return dict(ok=True, servers=[summary(r) for r in rows])
    if action in ("backups", "copies", "ipv6", "ipv4", *WARNINGS):
        return await options(pool, uid, action, body, cfg)
    if action == "prices":
        if sid is not None:
            await owned(pool, uid, sid)
            unit = await _pricing(pool, renewal_unit(sid))
            return dict(ok=True, prices={p: price(unit * n, cfg["vps"]) for p, n in MONTHS.items()})
        data = await _pricing(pool, catalog())
        periods = [p for p in MONTHS if p in data["periods"]]
        if not periods:
            raise ValueError("Сроки аренды пока недоступны. Попробуй чуть позже.")
        offers = await asyncio.gather(*(offer(pool, uid, dict(body, product="vps", period=p),
                                              cfg, cached=True) for p in periods), return_exceptions=True)
        prices = {p: result[1] for p, result in zip(periods, offers) if isinstance(result, tuple)}
        if not prices:
            raise offers[0]
        return dict(ok=True, prices=prices)
    if action in ("check", "pay"):
        order = dict(body, product=product(body))
        if action == "pay":
            return await gift_shop.checkout(uid, order)
        fields, total = await offer(pool, uid, order, cfg, cached=True)
        if "addon" in fields:
            return dict(ok=True, price=total, label=ADDONS[fields["addon"]])
        return dict(ok=True, price=total, months=MONTHS[fields["period"]])
    if action in ("card", "images", "reveal"):
        row = await owned(pool, uid, sid)
        if action == "images":
            return dict(ok=True, images=images(await catalog(), row))
        if action == "reveal":
            if row["status"] == "provisioning":
                return dict(ok=True, password=None)
            if not row["password"]:
                row = await manage(pool, uid, "status", body)
            return dict(ok=True, password=row["password"])
    else:
        row = await manage(pool, uid, action, body)
        if action == "vnc":
            return row
        if action == "delete":
            from handlers_vps import refresh_card
            await refresh_card(row)
    return dict(ok=True, power_timeout=row.get("power_timeout", False),
                server=dict(summary(row), **{k: row[k] for k in ("protocol", "port", "login")}))


async def admin(cfg):
    result = dict(ready=client.ready, servers=[])
    rows = await (await get_pool()).fetch(
        "SELECT uid,server_id,location,idx,os,status,ip,expires_at FROM astravps_servers "
        "WHERE status NOT IN ('deleted','refunded') ORDER BY server_id DESC")
    result["servers"] = [dict(r, expires_at=str(r["expires_at"] or "")[:10]) for r in rows]
    if client.ready:
        try:
            balance = (await client.balance())["balance_rub"]
            result.update(balance=balance, low=Decimal(str(balance)) < Decimal(cfg["vpsThreshold"]))
        except (AstraError, KeyError):
            pass
        try:
            result["presets"] = [{k: p[k] for k in ("idx", *RESOURCES)} for p in (await catalog())["presets"]]
        except (AstraError, KeyError):
            pass
    return result


async def webhook(request):
    raw = await request.read()
    if not signature(request.headers.get("X-Astra-Timestamp"), raw, request.headers.get("X-Astra-Signature")):
        return web.Response(status=403)
    try:
        event = json.loads(raw)
        key, kind, sid = event["id"], event["type"], int(event["service_id"])
        if not key or not 0 < sid < 2**63:
            raise ValueError
    except (ValueError, KeyError, TypeError, OverflowError):
        return web.Response(status=400)
    if kind in ("server.status_changed", "server.ip_changed", "server.expiry_changed", "server.fup_changed"):
        # Signed snapshots may arrive out of order. Queue a fresh GET before acknowledging.
        pool = await asyncio.wait_for(get_pool(), timeout=2)
        await asyncio.wait_for(pool.execute(
            "INSERT INTO astravps_events(id,server_id,event) VALUES($1,$2,$3) ON CONFLICT(id) DO NOTHING",
            str(key), sid, kind), timeout=5)
    return web.Response(status=200)
