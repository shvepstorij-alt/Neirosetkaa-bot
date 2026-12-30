"""Private Telegram fallback for the VPS storefront and server cards."""
import asyncio
import json
import logging
from datetime import datetime, timezone
from html import escape
from math import ceil
from uuid import uuid4
from weakref import WeakValueDictionary

from aiogram import F
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CopyTextButton, FSInputFile, InlineKeyboardButton as Button, InlineKeyboardMarkup, WebAppInfo

import gift_shop
import gift_vps as vps
import service_faq
from config import bot, dp, WEBAPP_BASE_URL, webapp_url
from db import fk_get_order, get_coins, get_pool, is_blocked
from section_cover import ASSETS, show_section

_locks = WeakValueDictionary()
_pollers = set()
STATUSES = dict(active="Активен", provisioning="Создаётся", suspended="Приостановлен",
                expired="Срок истёк", pending_delete="Удаляется", deleted="Удалён")


class VPS(StatesGroup):
    rename = State()


def btn(title, action):
    return Button(text=title, callback_data="vp:" + action)


def kb(rows):
    return InlineKeyboardMarkup(inline_keyboard=rows)


def renewal_keyboard(sid):
    return kb([[btn("Продлить", f"renew:{sid}")]])


def spec(p):
    return f"{p['cpu']} vCPU · {p['ram']} ГБ RAM · {p['disk']} ГБ диска"


def backup_state(status):
    return {"active": "Подключены", "disabled": "Отключены", "pending": "Подключаются",
            "submitting": "Подключаются"}.get(status, "Проверяем статус")


def server_card(s, notice="", *, password=None, url=None, expires_in=600):
    sid = s["server_id"]
    title = escape(s["name"] or f"VPS #{sid}")
    status = STATUSES.get(s["status"], s["status"])
    state = s["power_status"] if s["status"] == "active" else None
    power = {"running": "включён", "stopped": "выключен", **vps.TRANSITIONS}.get(state)
    text = (f"<b>🖥 {title}</b> · {escape(status)}" + (" · " + power if power else "") +
            f"\n{spec(s)}\n{escape(s['location'].upper())} · {escape(s['os'])}")
    if s["expires_at"]:
        expiry = datetime.fromisoformat(s["expires_at"])
        days = max(0, ceil((expiry - datetime.now(timezone.utc)).total_seconds() / 86400))
        text += f"\nОсталось дней · {days} · до {expiry:%d.%m.%Y}"
    if s.get("limit"):
        text += f"\nОграничение скорости · {int(s['limit'])} Мбит/с"
    if notice:
        text = escape(notice) + "\n\n" + text
    rows, command = [], ""
    if s["status"] == "provisioning":
        rows.append([btn("Обновить", f"status:{sid}")])
    if s["status"] not in ("deleted", "pending_delete", "provisioning"):
        for key in ("ip", "protocol", "port", "login"):
            if s.get(key):
                text += f"\n{key.upper()} · <code>{escape(str(s[key]))}</code>"
        if all(s.get(k) for k in ("login", "ip", "port", "protocol")):
            ip, login, port = escape(s["ip"]), escape(s["login"]), int(s["port"])
            if s["protocol"].lower() == "ssh":
                flag = "" if port == 22 else f"-p {port} "
                command = f"ssh {flag}{s['login']}@{s['ip']}"
                text += f"\nТерминал · <code>{escape(command)}</code>"
            elif s["protocol"].lower() == "rdp":
                text += f"\nУдалённый рабочий стол · <code>{ip}:{port}</code> · войди как {login}"
        if password:
            text += f"\nПароль · <tg-spoiler>{escape(password)}</tg-spoiler>"
        if url:
            duration = "10 минут" if expires_in == 600 else f"{expires_in} сек."
            text += f"\nКонсоль · ссылка действует {duration}, одноразовая."
            rows.append([Button(text="Открыть консоль ↗", url=url)])
            if command:
                text += ("\n\nЭкран пустой или связь обрывается? Сервер при этом может работать. Подключись по SSH: "
                         "вставь команду в терминал и введи пароль (он не виден при вводе).")
                rows.append([Button(text="Скопировать команду SSH", copy_text=CopyTextButton(text=command))])
        controls = []
        if s["status"] == "active" and state not in vps.TRANSITIONS:
            if state != "running":
                controls.append(btn("Включить", f"start:{sid}"))
            if state != "stopped":
                controls.extend([btn("Выключить", f"stop:{sid}"), btn("Перезагрузить", f"reboot:{sid}")])
            if not power:
                text += "\nПитание не подтверждено."
        rows.extend([[btn("Скрыть пароль", f"card:{sid}") if password else btn("Пароль", f"reveal:{sid}"),
                      btn("Консоль", f"vnc:{sid}")],
                     [*controls, btn("Обновить", f"status:{sid}")],
                     [btn("Сменить ОС", f"images:{sid}"), btn("Сменить пароль", f"reset:{sid}")],
                     [btn("Переименовать", f"name:{sid}"), btn("Продлить", f"renew:{sid}")],
                     [btn("CPU и RAM", f"upgrade:{sid}"), btn("Бэкапы", f"backups:{sid}")],
                     [btn("IPv4", f"ipv4:{sid}"), btn("IPv6", f"ipv6:{sid}")],
                     [btn("Удалить сервер", f"remove:{sid}")]])
    rows.append([btn("‹ Мои серверы", "my")])
    if WEBAPP_BASE_URL and s["status"] not in ("deleted", "pending_delete"):
        rows.append([Button(text="Открыть Mini App", web_app=WebAppInfo(
            url=webapp_url("/webapp/shop", svc="vps", tab="my", server_id=sid)))])
    return text, kb(rows)


async def send_card(uid, msg, text, markup):
    if msg:
        try:
            await bot.edit_message_caption(chat_id=uid, message_id=msg, caption=text,
                                           parse_mode="HTML", reply_markup=markup)
            return msg
        except Exception as exc:
            if "message is not modified" in str(exc).lower():
                return msg
    sent = await bot.send_photo(uid, photo=FSInputFile(ASSETS / "cover_vps.png"), caption=text,
                                parse_mode="HTML", reply_markup=markup)
    return sent.message_id


async def bind(uid, sid, msg):
    pool = await get_pool()
    await pool.execute("UPDATE astravps_servers SET card_msg=NULL WHERE uid=$1 AND card_msg=$2", uid, msg)
    if sid:
        await pool.execute("UPDATE astravps_servers SET card_msg=$3 WHERE uid=$1 AND server_id=$2", uid, sid, msg)


async def refresh_card(row, notice="", msg=None):
    uid, sid = row["uid"], row["server_id"]
    if not msg and not row["card_msg"] and not notice:
        return
    s = dict(vps.summary(row), **{k: row[k] for k in ("protocol", "port", "login")})
    try:
        message = await send_card(uid, msg or row["card_msg"], *server_card(s, notice))
        await bind(uid, sid, message)
        return True
    except Exception as exc:
        logging.warning("VPS card refresh: %s", type(exc).__name__)
        return False


async def order_card(row, head, status, footer):
    uid, oid = row["user_id"], row["fk_order_id"]
    fields = json.loads(row["fields_json"])
    msg = fields["card"].get("msg")
    pool = await get_pool()
    from common import _order_ref_line
    ref = await _order_ref_line(oid)
    if not msg and fields.get("server_id"):
        msg = await pool.fetchval("SELECT card_msg FROM astravps_servers WHERE uid=$1 AND server_id=$2",
                                  uid, fields["server_id"])
    if row["status"] == "completed":
        server = await pool.fetchrow("SELECT * FROM astravps_servers WHERE uid=$1 AND (order_id=$2 OR server_id=$3)",
                                     uid, oid, fields.get("server_id"))
        if server:
            return await refresh_card(server, f"{head}\n{ref}", msg)
    detail = (vps.ADDONS[fields["addon"]] if fields.get("addon") else
              f"{spec(fields)} · {row['quantity']} мес.")
    text = (f"<b>{escape(head)}</b>\n{escape(ref)}\n{detail} · {row['price_rub']} ₽"
            f"\n{escape(status)}\n{escape(footer)}")
    message = await send_card(uid, msg, text, kb([[btn("Мои серверы", "my")]]))
    if message != fields["card"].get("msg"):
        await pool.execute("UPDATE giftapi_orders SET fields_json=jsonb_set(fields_json,'{card,msg}',to_jsonb($2::bigint)) "
                           "WHERE fk_order_id=$1", oid, message)
    return True


async def invoice(cb, state, d, mode):
    uid = cb.from_user.id
    coins = min(d["balance"], d["price"]) if mode == "coins" else 0
    method = "sbp" if coins and coins < d["price"] else mode
    order = d["order"]
    result = await gift_shop.checkout(uid, dict(order, product=vps.product(order),
        expPrice=d["price"], expCoins=coins, useCoins=bool(coins), method=method, checkout_id=d["checkout"]),
        card=dict(chat=uid, msg=cb.message.message_id))
    if not result["ok"]:
        raise ValueError(result["msg"])
    await state.clear()
    if not result.get("url") or result.get("paid"):
        return
    oid = result["orderId"]
    if (await fk_get_order(oid))["status"] != "pending":
        return
    notice = (f"Уже есть счёт на продление · {result['renewMonths']} мес. · {result['price']} ₽\n"
              if result.get("renewMonths") else "")
    if result.get("addonLabel"):
        notice = f"Уже есть счёт · {escape(result['addonLabel'])} · {result['price']} ₽\n"
    await show_section(cb.message, "vps", notice + f"🖥 VPS · к оплате {result['rest']} ₽",
                       kb([[Button(text="Оплатить ↗", url=result["url"])],
                           [btn("Проверить оплату", "bill:" + oid)], [btn("Отменить счёт", "cancel:" + oid)]]),
                       edit=True)


async def check_bill(uid, oid, cancel):
    from common import fk_check_order_status, fk_credit_paid_order, _web_pay_rollback
    row = await fk_get_order(oid)
    if not row or row["user_id"] != uid or not row["pack"].startswith("gft:vps"):
        raise ValueError("Заказ не найден.")
    if row["status"] != "pending":
        raise ValueError("Счёт уже закрыт. Проверь «Мои серверы».")
    checked = await fk_check_order_status(oid, for_cancel=cancel)
    status = (checked or {}).get("status")
    if status == "paid":
        await fk_credit_paid_order(oid, dict(user_id=uid, credits=0, amount=row["amount_rub"]),
                                   source="manual_check", checked=checked)
        raise ValueError("Платёж обрабатывается.")
    if not cancel or status not in ("new", "failed", "cancelled"):
        raise ValueError("Платёж пока не подтверждён.")
    await _web_pay_rollback(oid, uid, int(row["coins_spent"] or 0))
    if (await fk_get_order(oid))["status"] != "cancelled":
        raise ValueError("Платёж обрабатывается.")


async def poll_screen(cb, state, token, sid, action, delay=3):
    """Only update the screen that initiated the operation, without holding the chat lock while waiting."""
    uid = cb.from_user.id
    loop = asyncio.get_running_loop()
    deadline = loop.time() + vps.POWER_SECONDS
    try:
        for attempt in range(15):
            if delay > vps.POWER_SECONDS:
                return
            await asyncio.sleep(max(3, delay))
            if (await state.get_data()).get("token") != token:
                return
            try:
                result = await asyncio.wait_for(vps.api(uid, action, dict(server_id=sid)),
                                                timeout=max(2, deadline - loop.time()))
            except asyncio.TimeoutError:
                result = dict(error="Сервис временно не отвечает. Обнови статус позже.")
            except ValueError as exc:
                delay = getattr(exc, "retry", 0)
                if attempt < 14 and loop.time() + max(3, delay) <= deadline:
                    continue
                result = dict(error=str(exc))
            pending = (result.get("server", {}).get("power_status") in vps.TRANSITIONS
                       or result.get("pending"))
            delay = result.get("retry", 3)
            if pending and attempt < 14 and loop.time() < deadline and loop.time() + delay <= deadline + 3:
                continue
            async with _locks.setdefault(uid, asyncio.Lock()):
                if (await state.get_data()).get("token") == token:
                    await screen(cb, state, update=(action, sid, result))
            return
    except Exception as exc:
        logging.warning("VPS status poll: %s", type(exc).__name__)


async def screen(cb, state, *, update=None):
    uid, msg = cb.from_user.id, cb.message.message_id
    _, action, *args = cb.data.split(":")
    d = await state.get_data()
    await state.set_state(None)
    if update:
        action, sid, result = update
        args, d = [sid], {}
    elif action == "step":
        if d.get("token") != args[0] or d["msg"] != msg:
            raise ValueError("Этот шаг устарел. Открой VPS заново.")
        action, *args = d["steps"][int(args[1])]
    else:
        d = {}
    if action == "pay":
        return await invoice(cb, state, d, args[0])
    if action in ("bill", "cancel"):
        await check_bill(uid, args[0], action == "cancel")
        action = "home"
    steps, token = [], uuid4().hex[:12]

    def step(title, *value):
        steps.append(value)
        return btn(title, f"step:{token}:{len(steps)-1}")

    async def show(text, rows, sid=None):
        sent = await show_section(cb.message, "vps", text, kb(rows), edit=True)
        await bind(uid, sid, sent.message_id)
        await state.set_data(dict(d, steps=steps, token=token, msg=sent.message_id))

    def watch(target, delay=3):
        task = asyncio.create_task(poll_screen(cb, state, token, sid, target, delay))
        _pollers.add(task)
        task.add_done_callback(_pollers.discard)

    home = [btn("‹ VPS", "home")]
    if action == "home":
        return await show("<b>🖥 Аренда серверов VPS</b>\nВыбери конфигурацию и срок аренды.",
                          [[btn("Арендовать", "locations")], [btn("Мои серверы", "my")],
                           [step("❓ Вопросы и ответы", "faq")],
                           [Button(text="‹ Главное меню", callback_data="back_main")]])
    if action == "faq":
        if args:
            question, answer = service_faq.VPS[args[0]]
            return await show(f"<b>{escape(question)}</b>\n\n{escape(answer)}",
                              [[step("‹ Все вопросы", "faq")], home])
        return await show("<b>❓ VPS · вопросы и ответы</b>\nВыбери вопрос.",
                          [[step(q, "faq", i)] for i, (q, _) in enumerate(service_faq.VPS)] + [home])
    if action == "my":
        servers = (await vps.api(uid, "my", {}))["servers"]
        return await show("<b>Мои серверы</b>" if servers else "Серверов пока нет.",
                          [[btn(f"{s['name'] or s['server_id']} · {s['ip'] or s['status']}", f"status:{s['server_id']}")]
                           for s in servers] + [home])
    if action in ("locations", "plans", "os"):
        cat = await vps.api(uid, "catalog", {})
        if action == "locations":
            return await show("Выбери локацию", [[step(l["name"], "plans", l["code"], 0)] for l in cat["locations"]]+[home])
        loc = next(l for l in cat["locations"] if l["code"] == args[0])
        if action == "plans":
            page = args[1]
            rows = [[step(("⭐ " if p["popular"] else "") + spec(p) + f" · {p['price']} ₽", "os", args[0], p["idx"])]
                    for p in loc["plans"][page:page+8]]
            nav = [step(label, "plans", args[0], i) for label, i in (("‹", page-8), ("›", page+8))
                   if 0 <= i < len(loc["plans"])]
            return await show(escape(loc["name"]) + " · ориентир за месяц\n⭐ Популярные тарифы",
                              rows + ([nav] if nav else []) + [[btn("‹ Локации", "locations")]])
        p = next(p for p in loc["plans"] if p["idx"] == args[1])
        return await show(spec(p) + "\nВыбери ОС", [[step(o["label"], "period", dict(
            idx=p["idx"], location=args[0], os=o["key"]), cat["periods"])] for o in p["images"]]
            + [[step("‹ Тарифы", "plans", args[0], 0)]])
    if action in ("renew", "period"):
        if action == "renew":
            sid = int(args[0])
            await vps.owned(await get_pool(), uid, sid)
            order, periods = dict(server_id=sid), vps.MONTHS
        else:
            order, periods = args
        prices = (await vps.api(uid, "prices", order))["prices"]
        rows = [[step(f"{vps.MONTHS[p]} мес. · {prices[p]} ₽", "check", dict(order, period=p))]
                for p in periods if p in prices]
        if action == "period" and vps.backups_available(await vps.catalog()):
            rows.append([step("✓ Ежедневные копии" if order.get("backups") else "+ Ежедневные копии",
                              "period", dict(order, backups=not order.get("backups")), periods)])
        return await show("Выбери срок аренды" + (" с копиями" if order.get("backups") else ""), rows+[home])
    if action == "check":
        order = args[0]
        r = await vps.api(uid, "check", order)
        balance = max(0, int(await get_coins(uid)))
        d.update(order=order, balance=balance, price=r["price"], checkout=uuid4().hex)
        rows = [[step("СБП", "pay", "sbp"), step("Картой", "pay", "card")]]
        if balance:
            rows.append([step(f"🪙 {min(balance,r['price'])}" + (f" + СБП {r['price']-balance} ₽"
                                if balance < r["price"] else ""), "pay", "coins")])
        if "addon" in order:
            label = r["label"]
            if order["addon"] == "upgrade":
                label += f" · {order['cpu']} vCPU · {order['ram']} ГБ до конца аренды"
            return await show(f"<b>{label}</b>\nVPS #{order['server_id']} · {r['price']} ₽", rows+[home])
        label = (f"Продление VPS #{order['server_id']}" if "server_id" in order else
                 f"{order['location'].upper()} · тариф #{order['idx']} · {escape(order['os'])}")
        if order.get("backups"):
            label += " · с резервными копиями"
        notice = ("\nПродлеваем помесячно. При отказе вернём остаток монетками."
                  if order.get("server_id") and r["months"] > 1 else "")
        return await show(f"<b>{label}</b>\n{r['months']} мес. · {r['price']} ₽{notice}", rows+[home])
    sid = int(args[0])
    body = dict(server_id=sid)
    back = [btn("‹ Сервер", f"card:{sid}")]
    if update and result.get("error"):
        return await show(escape(result["error"]), [[btn("Обновить", f"{action}:{sid}")], back])
    if action == "upgrade":
        s = (await vps.api(uid, "card", body))["server"]
        cpu, ram = args[1:] or (s["cpu"], s["ram"])
        rows = []
        for label, dc, dr in (("CPU", 1, 0), ("RAM", 0, 1)):
            rows.append([step(sign + " " + label, "upgrade", sid, cpu+i*dc, ram+i*dr)
                         for sign, i in (("−", -1), ("+", 1))
                         if cpu+i*dc >= s["cpu"] and ram+i*dr >= s["ram"]])
        if (cpu, ram) != (s["cpu"], s["ram"]):
            rows.append([step("Рассчитать доплату", "check", dict(body, addon="upgrade", cpu=cpu, ram=ram))])
        return await show(f"{spec(s)}\nНовая конфигурация · {cpu} vCPU · {ram} ГБ RAM\nДиск не изменится.",
                          rows+[back])
    if action == "warn":
        op, params = args[1:]
        selection = ""
        if op == "restore":
            selection = "Копия · " + escape(str(next(iter(params["ref"].values())))) + "\n"
        return await show(selection + "⚠️ " + vps.WARNINGS[op], [[step("Подтвердить", "confirmed", sid, op, params,
                                                           uuid4().hex)], back])
    if action == "confirmed":
        if cb.data.split(":")[1] != "step":
            raise ValueError("Нужно подтверждение.")
        op, params, request_id = args[1:]
        response = await vps.api(uid, op, dict(body, **params, confirm=True, request_id=request_id))
        if response.get("status") == "cancelled":
            return await show("Поставщик отменил запрос.", [back])
        target = "ipv6" if op == "ipv6/delete" else "backups"
        await show("Запрос отправлен. Проверяем статус…",
                   [[btn("Проверить статус", f"{target}:{sid}")], back])
        watch(target, response.get("retry", 3))
        return
    if action in ("backups", "copies", "ipv6", "ipv4"):
        if not update:
            result = await vps.api(uid, action, body)
        def buy(addon, **params):
            return step(vps.ADDONS[addon], "check", dict(body, addon=addon, **params))

        rows = []
        if action == "ipv4":
            text = (f"IPv4 · <code>{escape(result['ip'] or '—')}</code>\n"
                    f"Смена или дополнительный адрес · {result['price']} ₽. Дополнительный IP на 30 дней, "
                    "далее вместе с продлением VPS.")
            text += "".join(f"\n<code>{escape(ip)}</code>" for ip in result["extra"])
            rows = [[buy("change-ip", expected_ip=result["ip"])], [buy("add-ip")]]
        elif action == "ipv6":
            text = "IPv6 · " + escape(result["subnet"] or "нет данных")
            text += "".join(f"\n<code>{escape(ip)}</code>" for ip in result["addresses"])
            if result["pending"]:
                text += "\nНастраиваем IPv6…"
            elif result["operation"] == "paused":
                text += "\nЗаявку проверяет поддержка. Повторно платить не нужно."
            elif result["operation"] == "cancelled":
                text += "\nПоследняя операция отменена."
            elif not result["current"]:
                text += "\nСвежих данных нет. Обнови через минуту."
            elif not result["addresses"] and result["available"]:
                text += "\nНа новых VPS адрес выдаётся бесплатно. Проверь через минуту."
            elif not result["available"]:
                text += "\nIPv6 пока недоступен в этой локации."
            if result["available"] and result["subnet"]:
                text += "\nПосле смены обнови AAAA-записи."
                rows = [[buy("ipv6/change")], [step("Удалить IPv6", "warn", sid, "ipv6/delete", {})]]
            elif result["available"]:
                rows = [[buy("ipv6/add")]]
        elif action == "copies":
            text = ("Выбери копию для восстановления" if result["copies"] else
                    "Копий пока нет, первая появится после ночного запуска.")
            rows = [[step(c["label"], "warn", sid, "restore", dict(ref=c["ref"]))] for c in result["copies"]]
            back = [btn("‹ Резервные копии", f"backups:{sid}")]
        else:
            text = (f"Ежедневные копии · {result['monthly']} ₽/мес.\nПодключение до конца аренды. "
                    f"Хранятся до {int(result['retention'])} копий.\n" + escape(backup_state(result["status"])))
            if result["restore"]:
                text += "\nЗаявка на восстановление · " + escape(result["restore"])
            if result["status"] == "active":
                rows.append([step("Отключить копии", "warn", sid, "backups/off", {})])
            elif result["available"] and result["status"] == "disabled":
                end = datetime.fromtimestamp(result["period_end"], timezone.utc)
                text += f"\nДо {end:%d.%m.%Y} · {result['first']} ₽"
                rows.append([buy("backups")])
            elif result["status"] == "disabled":
                text += "\nПодключение временно недоступно."
            rows.append([btn("Копии и восстановление", f"copies:{sid}")])
        rows.append([btn("Обновить", f"{action}:{sid}")])
        if result.get("pending") and update:
            text += "\nПроверь статус позже кнопкой «Обновить»."
        await show(text, rows+[back])
        if result.get("pending") and not update:
            watch(action, result.get("retry", 3))
        return
    if action == "images":
        images = (await vps.api(uid, action, body))["images"]
        return await show("Выбери новую ОС" if images else "Нет подходящих образов ОС.",
                          [[step(o["label"], "wipe", sid, o["key"])] for o in images]+[back])
    if action in ("remove", "final", "wipe", "reset"):
        if action in ("remove", "final"):
            title = "Удалить VPS?" if action == "remove" else "Подтверди окончательное удаление VPS."
            return await show(f"⚠️ {title} Все данные будут стёрты. Деньги не возвращаются.",
                              [[step("Удалить без возврата", "final" if action == "remove" else "delete", sid)], back])
        title = "Сменить пароль" if action == "reset" else "Установить " + escape(args[1])
        return await show(f"⚠️ {title}? Все данные будут стёрты.",
                          [[step("Подтвердить", "password" if action == "reset" else "reinstall", *args)], back])
    if action == "name":
        d["sid"] = sid
        await show("Пришли новое название сервера (2–60 символов).", [back])
        return await state.set_state(VPS.rename)
    if action in ("delete", "password", "reinstall"):
        if cb.data.split(":")[1] != "step":
            raise ValueError("Нужно подтверждение.")
        body.update(confirm=True, no_refund=True)
        if action == "reinstall":
            body["os"] = args[1]
    notice = "Команда принята" if action in ("password", "reinstall") else ""
    try:
        r = result if update else await vps.api(uid, action, body)
    except (vps.AstraError, asyncio.TimeoutError):
        if action != "status":
            raise
        r = await vps.api(uid, "card", body)
        notice = "Не удалось обновить статус, показаны последние данные"
    s = r.get("server") or (await vps.api(uid, "card", body))["server"]
    pending = s["power_status"] in vps.TRANSITIONS
    if r.get("power_timeout") or (pending and update):
        notice = vps.POWER_TIMEOUT
    if action == "reveal" and not r.get("password"):
        notice = "Пароль пока недоступен. Обнови статус сервера."
    text, markup = server_card(s, notice, password=r.get("password"), url=r.get("url"),
                               expires_in=r.get("expires_in", 600))
    if action in ("reveal", "vnc"):
        # Avoid passing credentials through the generic exception logger.
        message = await send_card(uid, msg, text, markup)
        await bind(uid, sid, message)
        await state.set_data(dict(token=token, msg=message, steps=[]))
        return
    await show(text, markup.inline_keyboard, sid)
    if pending and not update:
        watch("status")


@dp.callback_query(F.data.startswith("vp:"))
async def vps_callback(cb, state):
    uid = cb.from_user.id
    if cb.message.chat.id != uid or await is_blocked(uid) or not await gift_shop.enabled("vps"):
        return await cb.answer("Раздел недоступен.", show_alert=True)
    try:
        async with _locks.setdefault(uid, asyncio.Lock()):
            await screen(cb, state)
        await cb.answer()
    except ValueError as exc:
        await cb.answer(str(exc)[:180], show_alert=True)
    except Exception as exc:
        logging.warning("VPS callback: %s", type(exc).__name__)
        await cb.answer("Не удалось обновить карточку. Попробуй ещё раз.", show_alert=True)


@dp.message(VPS.rename, F.text)
async def rename(message, state):
    uid = message.from_user.id
    if message.chat.id != uid or await is_blocked(uid):
        return
    d = await state.get_data()
    try:
        result = await vps.api(uid, "rename", dict(server_id=d["sid"], name=message.text))
        await state.clear()
        msg = await send_card(uid, d["msg"], *server_card(result["server"], "Название изменено"))
        await bind(uid, d["sid"], msg)
    except ValueError as exc:
        await message.answer(escape(str(exc)))
