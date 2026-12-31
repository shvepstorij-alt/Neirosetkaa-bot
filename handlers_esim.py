"""Одна приватная карточка eSIM от поиска страны до выдачи QR."""
import asyncio
import json
import logging
from html import escape
from pathlib import Path
from uuid import uuid4
from weakref import WeakValueDictionary

from aiogram import F
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (BufferedInputFile, FSInputFile, InlineKeyboardButton as Button,
                           InlineKeyboardMarkup, InputMediaPhoto, WebAppInfo)

import gift_esim as esim
import gift_shop
import service_faq
from config import dp, webapp_url
import config as _cfg
from db import fk_get_order, get_coins, get_pool, is_blocked
from esim_countries import flag
from section_cover import RETRY_ADVICE

# Валидация тарифов и системные библиотеки используют один и тот же ValueError.
# В уведомление Telegram допускаем только известные клиентские подсказки.
_ESIM_NOTICES = {
    "Выбери срок тарифа.", "eSIM не найдена.", "eSIM отменена.",
    "Эту eSIM нельзя пополнить. Выбери новую eSIM.",
    "Тарифы закончились. Выбери другое направление.", "Проверь заказ ещё раз.",
    "Услуга eSIM выключена.", "Тариф недоступен. Выбери другой.",
    "Тариф закончился. Выбери другой.", "Выбери способ оплаты.",
    "Подтверждение устарело. Открой заказ заново.",
    "Ссылку создать не удалось. Попробуй ещё раз или выбери другой способ.",
    "Проверяем оплату. Не плати повторно, проверь «Мои покупки».",
    "Проверяем оплату монетками. Не плати повторно.",
}

BANNER = Path(__file__).with_name("webapp_assets") / "esim_banner.png"
_banner_id = None
_locks = WeakValueDictionary()
TERMS = {"1-7": "1–7 дней", "8-15": "8–15 дней", "16-30": "16–30 дней", "30+": "больше 30"}
LINE = "\n━━━━━━━━━━━━\n"


class Es(StatesGroup):
    q = State()


def money(n):
    return f"{n:,} ₽".replace(",", " ")


def volume(p):
    return "∞ Безлимит" if p["unlimited"] else f"{p['gb']:g} ГБ".replace(".", ",")


def allowances(p):
    return f"📞 {p['minutes']} мин · ✉️ {p['sms']} SMS"


def choice(p):
    n = p["days"]
    unit = ("дней" if 11 <= n % 100 <= 14 else "день" if n % 10 == 1 else
            "дня" if n % 10 in (2, 3, 4) else "дней")
    text = f"{flag(p['dest'])} {escape(p['dest_name'][:65])} · <b>{volume(p)} · {n} {unit}</b>"
    return text + ("\n" + allowances(p) if p.get("kind") == "voice" else "")


def network(p):
    names = dict.fromkeys(n["network_name"] for n in p["networks"] if n.get("network_name"))
    speed = str(p.get("connectivity") or "")
    fast = "/".join(s for s in ("4G", "5G") if s in speed)
    label = (f"{p['country_count']} стр." if p["country_count"] > 1
             else ", ".join(list(names)[:3])[:70])
    return escape(" · ".join(filter(None, [label, fast or speed[:24]])))


def app_button(text="📱 Мои eSIM в Mini App", **params):
    return Button(text=text, web_app=WebAppInfo(url=webapp_url("/webapp/shop", svc="esim", tab="my", **params)))


def _icon_id(key):
    ids = getattr(_cfg, "UI_EMOJI_IDS", None)
    return ids.get(key, "") if isinstance(ids, dict) else ""


def _emoji(key, fallback):
    eid = _icon_id(key)
    return f'<tg-emoji emoji-id="{eid}">{fallback}</tg-emoji>' if eid else fallback


def _E():
    return _emoji("gift_esim", "🌍")


def _ebtn(text, data):
    eid = _icon_id("gift_esim")
    if eid:
        return Button(text=text, callback_data=data, icon_custom_emoji_id=eid)
    return Button(text="🌍 " + text, callback_data=data)


def cb_btn(text, data):
    return Button(text=text, callback_data="es:" + data)


async def update_card(bot, uid, card, caption, markup, *, message=None, oid=None, qr=None, remove_qr=False):
    """Both FSM and paid orders use the same Telegram edit/fallback path."""
    global _banner_id
    kwargs = dict(caption=caption, parse_mode="HTML")
    target = dict(chat_id=uid, message_id=card.get("msg"), reply_markup=markup)
    if card.get("msg") and card.get("chat") == uid:
        try:
            if qr or remove_qr:
                photo = BufferedInputFile(qr, filename="esim.png") if qr else _banner_id or FSInputFile(BANNER)
                media = InputMediaPhoto(media=photo, **kwargs)
                await bot.edit_message_media(media=media, **target)
            else:
                await bot.edit_message_caption(**kwargs, **target)
            return card
        except Exception as exc:
            if "message is not modified" in str(exc).lower():
                return card
            logging.info("eSIM edit fallback: %s", type(exc).__name__)
    send = message.answer_photo if message else bot.send_photo
    if not message:
        kwargs["chat_id"] = uid
    photo = BufferedInputFile(qr, filename="esim.png") if qr else _banner_id or FSInputFile(BANNER)
    try:
        sent = await send(photo=photo, reply_markup=markup, **kwargs)
    except Exception:
        if not isinstance(photo, str):
            raise
        sent = await send(photo=FSInputFile(BANNER), reply_markup=markup, **kwargs)
    if not qr and sent.photo:
        _banner_id = sent.photo[-1].file_id
    card = {"chat": uid, "msg": sent.message_id}
    if oid:
        await (await get_pool()).execute(
            "UPDATE giftapi_orders SET fields_json=jsonb_set(fields_json,'{card}',$3::jsonb) "
            "WHERE fk_order_id=$1 AND user_id=$2", oid, uid, json.dumps(card))
    return card


async def order_card(bot, row, head, status, footer):
    uid, oid = row["user_id"], row["fk_order_id"]
    plan = json.loads(row["fields_json"])
    order = await fk_get_order(oid) or {}
    ref = f" · заказ #{order['num']}" if order.get("num") else ""
    fk = f"\n🧾 Номер Kassa {escape(str(order['fk_intid']))}" if order.get("fk_intid") else ""
    topup = row["product"] == "esim_topup"
    rows = [[app_button()]]
    qr = None
    amount = money(row["price_rub"])
    if row["status"] == "completed" and not topup:
        sim = await (await get_pool()).fetchrow(
            "SELECT * FROM giftapi_esims WHERE uid=$1 AND order_id=$2 AND status<>'revoked'", uid, oid)
        if not sim or sim.get("status") == "revoked":
            return False
        number = None
        if plan.get("kind") == "voice":
            number = json.loads(sim["details"]).get("number")
            if not number and not sim.get("last_checked_at"):
                try:
                    current = await esim.refresh(await get_pool(), sim)
                    number = json.loads(current["details"]).get("number")
                except Exception as exc:
                    logging.warning("GiftAPI eSIM number %s: %s", oid, type(exc).__name__)
        qr = await asyncio.to_thread(esim.qr_png, sim["qr_code_text"])
        caption = (f"<b>✅ eSIM готова{ref}</b>" + LINE + choice(plan)
                   + f" · ICCID ••{escape(sim['iccid'][-6:])}"
                   + (f"\nНомер: <code>{escape(number)}</code>" if number else "") + fk + "\n\n"
                   "1️⃣ Установи сейчас, пока есть Wi-Fi\n"
                   "2️⃣ В поездке включи эту eSIM и «Роуминг данных»\n"
                   "3️⃣ Выбери её для мобильных данных\nСрок пойдёт с первого подключения.")
        install = [Button(text=text, url=sim[key]) for key, text in (
            ("universal_link", "🍏 Установить на iPhone"), ("android_universal_link", "🤖 На Android"))
            if (sim.get(key) or "").startswith("https://")]
        rows = ([install] if install else []) + [[cb_btn("🔑 Ручная установка", f"manual:{sim['id']}"),
                                                cb_btn("📊 Остаток", f"usage:{sim['id']}")], *rows]
    elif row["status"] == "processing":
        method = {"card": "Картой", "sbp": "СБП", "coins": "Монетками"}.get(order.get("payment_method"), "")
        if order.get("coins_spent") and method == "СБП":
            method += " + монетки"
        action = "добавляем пакет" if topup else "готовим eSIM"
        caption = (f"<b>{_E()} eSIM{ref}</b>" + LINE + choice(plan) + fk + f"\n💰 Оплачено {amount}"
                   + (f" · {method}" if method else "") + f"\n\nСтатус: ⚙️ {action}… обычно 10–60 секунд")
        rows = [[app_button("📱 Открыть в Mini App", order=oid)]]
    else:
        caption = (f"<b>{escape(head)}{ref}</b>" + LINE + choice(plan) + fk
                   + f"\n💰 {amount}\nСтатус: {escape(status)}\n{escape(footer)}")
    await update_card(bot, uid, plan.get("card") or {}, caption, InlineKeyboardMarkup(inline_keyboard=rows),
                      oid=oid, qr=qr, remove_qr=row["status"] == "supplier_refunded")
    return True


def chunks(items, size=2):
    return [items[i:i+size] for i in range(0, len(items), size)]


def page_buttons(page, total, size, prefix):
    buttons = []
    if page:
        buttons.append(("‹ Ранее", f"{prefix}:{page-1}"))
    if (page+1)*size < total:
        buttons.append(("Ещё ›", f"{prefix}:{page+1}"))
    return buttons


async def screen(uid, d, action):
    """Return caption and rows. Only the actions shown on this screen will be accepted."""
    key, _, arg = action.partition(":")
    step, title = 1, _E() + " eSIM для поездки"
    rows, back = [], "menu"
    if key == "faq":
        if arg:
            question, answer = service_faq.ESIM[int(arg)]
            text, rows = f"<b>{escape(question)}</b>\n\n{escape(answer)}", [[("‹ Все вопросы", "faq")]]
        else:
            text = f"<b>{_E()} eSIM · вопросы и ответы</b>\nВыбери вопрос."
            rows = [[(q, f"faq:{i}")] for i, (q, _) in enumerate(service_faq.ESIM)]
        return text, rows + [[("‹ К выбору страны", "home")]]
    if key in ("home", "search", "regions", "find"):
        data = await gift_shop.esim_api(uid, "directions", {"voice": True, "q": d.get("q", "") if key == "find" else ""})
        def tile(x):
            return (x["flag"] + " " + x["name"], "dest:" + x["dest"])
        if key == "home":
            popular = data["popular"]
            rows = chunks([tile(x) for x in popular if x["scope"] == "country"][:6], 3)
            rows += chunks([tile(x) for x in popular if x["scope"] != "country"][:2])
            rows.append([("🔎 Найти страну", "search"), ("🌐 Регионы", "regions")])
            rows.append([("❓ Вопросы и ответы", "faq")])
            text = "Интернет за границей без роуминга. QR-код сразу после оплаты.\n\nКуда едешь? Выбери страну или напиши её название."
        else:
            back = "home"
            items = data["directions"]
            if key == "regions":
                items = [x for x in items if x["scope"] != "country"]
            page = int(arg or 0)
            rows = chunks([tile(x) for x in items[page*10:page*10+10]])
            rows.append(page_buttons(page, len(items), 10, key))
            text = "Выбери направление или напиши название страны." if items else "Не нашёл страну. Попробуй другое название."
    elif key in ("dest", "kind"):
        step, back = 2, "home"
        if key == "dest":
            d["dest"] = arg
        data = await gift_shop.esim_api(uid, "plans", dict(
            voice=True, dest=d["dest"], kind=arg if key == "kind" else None, all=True))
        plans = data["plans"]
        if not plans:
            raise ValueError("Тарифы закончились. Выбери другое направление.")
        # Use the first catalog plan for network details, before best() filters offers.
        p = plans[0]
        d["kind"] = data["kind"]
        d["name"] = f"{flag(d['dest'])} {escape(p['dest_name'][:65])}"
        net = network(p)
        text = d["name"] + (" · " + net if net else "") + "\n\nНа сколько дней едешь?"
        rows = chunks([(TERMS[k], "term:"+k) for k in data["terms"]])
    elif key in ("term", "all"):
        step, back = 3, "kind:" + d.get("kind", "data")
        if key == "term":
            d["term"] = arg
        page = int(arg) if key == "all" else 0
        data = await gift_shop.esim_api(uid, "plans", dict(voice=True, dest=d["dest"], term=d["term"], kind=d.get("kind"),
                                                          all=key == "all", offset=20*page))
        d["list"] = action
        text = f"{d['name']} · {TERMS[d['term']]}\n\nВыбери тариф ↓"
        for p in data["plans"]:
            count = f" · {p['country_count']} стр." if p["country_count"] > 1 else ""
            star = "⭐ " if p["gb"] == 5 else ""
            if p["kind"] == "voice":
                count = " · " + allowances(p)
                star = ""
            rows.append([(f"{star}{volume(p)} · {p['days']} дн{count} · {money(p['price'])}", "pick:"+p["sku"])])
        if key == "all":
            rows.append(page_buttons(page, data["total"], 20, "all"))
            back = "term:" + d["term"]
        elif data["total"] > len(rows):
            rows.append([(f"Все тарифы ({data['total']})", "all:0")])
    else:
        step, back = 4, d["list"]
        if key == "pick":
            p = (await gift_shop.esim_api(uid, "check", dict(voice=True, dest=d["dest"], sku=arg)))["plan"]
            d.update(plan={k: p[k] for k in ("dest", "dest_name", "sku", "gb", "days", "unlimited", "price",
                                             "country_names", "can_renew", "throttled", "kind", "minutes",
                                             "sms", "notice") if k in p}, net=network(p),
                     coins=int(await get_coins(uid)), checkout_id=uuid4().hex)
        p = d["plan"]
        title = _E() + " eSIM" + (f" · заказ #{d['num']}" if d.get("num") else " · проверка заказа")
        text = choice(p) + (" · " + d["net"] if d["net"] else "")
        if p.get("kind") == "voice":
            text += "\n\n⚠️ " + escape(p["notice"]) + "\n"
        location = "в Турции" if p["dest"] == "TR" else "в поездке"
        text += f"\n⏱ Срок пойдёт с первого подключения {location}"
        if p["throttled"]:
            text += "\nПосле лимита скорость снизится"
        if p["can_renew"]:
            text += "\n➕ Можно докупить трафик"
        text += "\n📱 Нужен телефон с eSIM (iPhone XS+, большинство Android с 2020)"
        if key == "invoice":
            rows = [[Button(text=f"💳 Оплатить {money(d['rest'])}", url=d["url"])]]
            if d["rest"] < p["price"]:
                text += f"\n🪙 Монетками: {p['price']-d['rest']}"
        else:
            rows = [[("⚡ СБП", "pay:sbp"), ("💳 Картой", "pay:card")]]
            if d["coins"] > 0:
                rest = p["price"] - d["coins"]
                label = f"🪙 Монетками (есть {d['coins']})" + (f" + СБП {money(rest)}" if rest > 0 else "")
                rows.append([(label, "pay:coins")])
            rows.append([("❓ Мой телефон подходит?", "compat")])
            if len(p["country_names"]) > 1:
                rows.append([(f"🌐 Страны ({len(p['country_names'])})", "countries:0")])
        due = d["rest"] if key == "invoice" else p["price"]
        text += f"\n\n💰 К оплате: <b>{money(due)}</b>\nСтатус: ⏳ ожидаем оплату"
        if key in ("compat", "countries"):
            rows, back = [], "check"
            if key == "compat":
                text = (choice(p) + "\n\niPhone XS / XR и новее → Настройки → Сотовая связь → Добавить eSIM."
                        "\nAndroid → Настройки → SIM → Добавить eSIM.\nМодели для Китая с двумя физическими SIM "
                        "и телефоны с привязкой к оператору не подходят.")
                rows = [[("Поддерживает — продолжить", "check")]]
            else:
                countries, page = p["country_names"], int(arg)
                text = choice(p) + "\n\n" + escape(", ".join(countries[page*12:page*12+12]))
                rows = [page_buttons(page, len(countries), 12, "countries")]
            text += f"\n💰 {money(p['price'])} · проверка заказа"
    if key in ("dest", "kind", "term", "all") and len(data["kinds"]) > 1:
        rows.insert(0, [("✓ " + label if data["kind"] == kind else label, "kind:" + kind)
                        for kind, label in (("data", "Интернет"), ("voice", "Интернет + звонки"))])
    if key == "invoice":
        rows.append([("✕ Отменить счёт", "cancel")])
    else:
        rows.append([("‹ Назад", back), ("✕ Отмена", "cancel")])
    return f"<b>{title}</b> · Шаг {step} из 4" + (LINE if step > 1 else "\n") + text, rows


async def show(bot, state, uid, d, action, message=None, notice=""):
    caption, rows = await screen(uid, d, action)
    buttons, actions = [], []
    token = uuid4().hex[:12]
    for row in filter(None, rows):
        line = []
        for item in row:
            if isinstance(item, Button):
                line.append(item)
            else:
                text, value = item
                line.append(cb_btn(text, f"{token}:{len(actions)}"))
                actions.append(value)
        buttons.append(line)
    markup = InlineKeyboardMarkup(inline_keyboard=buttons)
    card = await update_card(bot, uid, d.get("card", {}), caption+notice, markup,
                             message=message, oid=d.get("oid"))
    await state.set_data(dict(d, card=card, token=token, actions=actions))
    await state.set_state(Es.q if action.split(":")[0] in ("home", "search", "find", "regions") else None)


async def pay(cb, state, d, method):
    uid, plan = cb.from_user.id, d["plan"]
    coins = min(d["coins"], plan["price"]) if method == "coins" else 0
    if coins and coins < plan["price"]:
        method = "sbp"
    result = await gift_shop.checkout(uid, dict(
        product="esim", voice=True, dest=plan["dest"], sku=plan["sku"], method=method,
        expPrice=plan["price"], expCoins=coins, useCoins=bool(coins), checkout_id=d["checkout_id"]
    ), card=d["card"])
    if result.get("error") in ("stale", "price_changed"):
        d["plan"] = dict(plan, price=result["price"])
        d.update(coins=result.get("balance", d["coins"]), checkout_id=uuid4().hex)
        return await show(cb.bot, state, uid, d, "check", notice="\n"+escape(result["msg"]))
    if result.get("error") == "closed":
        return await show(cb.bot, state, uid, d, "pick:"+plan["sku"], notice="\nСчёт закрыт. Проверь цену.")
    if not result["ok"]:
        raise ValueError(result.get("msg") or "Проверь заказ ещё раз.")
    if result.get("paid") or result.get("paidByCoins") or not result.get("url"):
        # The payment worker owns the card now. Never overwrite its QR with an invoice.
        return await state.clear()
    oid = result["orderId"]
    order = await fk_get_order(oid)
    if order["status"] != "pending":
        return await state.clear()
    d.update(oid=oid, url=result["url"], rest=result["rest"], num=order.get("num"))
    await show(cb.bot, state, uid, d, "invoice")


async def after_delivery(cb, key, sim_id):
    pool = await get_pool()
    sim = await esim.owned(pool, cb.from_user.id, int(sim_id))
    if key == "manual":
        await cb.answer()
        return await cb.message.answer(
            f"SM-DP+ адрес\n<code>{escape(sim['smdp'])}</code>\n\n"
            f"Код активации\n<code>{escape(sim['matching_id'])}</code>", parse_mode="HTML")
    s = esim.summary(await esim.refresh(pool, sim))
    amount = "Безлимит" if s["unlimited"] else (
        f"Осталось {s['rem_gb']:.2f} ГБ" if s["rem_gb"] is not None else "Остаток пока неизвестен")
    days = f" · ещё {s['days_left']} дн." if s["days_left"] is not None else ""
    await cb.answer(f"{s['dest_name']} · {amount}{days}", show_alert=True)


@dp.callback_query(F.data.startswith("es:"))
async def esim_callback(cb, state):
    uid = cb.from_user.id
    if cb.message.chat.id != uid or await is_blocked(uid):
        return await cb.answer("Открой личный чат с ботом.", show_alert=True)
    _, key, *args = cb.data.split(":")
    try:
        if key in ("manual", "usage"):
            return await after_delivery(cb, key, args[0])
        if not await gift_shop.enabled("esim"):
            return await cb.answer("Услуга eSIM выключена.", show_alert=True)
        async with _locks.setdefault(uid, asyncio.Lock()):
            d = await state.get_data()
            action = key
            if key not in ("menu", "start"):
                if (key != d.get("token") or d["card"]["msg"] != cb.message.message_id
                        or not args[0].isdigit() or int(args[0]) >= len(d["actions"])):
                    return await cb.answer("Этот шаг устарел. Открой eSIM заново.", show_alert=True)
                action = d["actions"][int(args[0])]
                if d.get("oid"):
                    # Release reserved coins only if the invoice is still unpaid.
                    from common import _web_pay_rollback, fk_check_order_status, fk_credit_paid_order
                    oid = d["oid"]
                    invoice = await fk_get_order(oid)
                    if not invoice or invoice["user_id"] != uid or invoice["status"] != "pending":
                        return await cb.answer("Счёт уже закрыт.", show_alert=True)
                    if action != "cancel":
                        return await cb.answer("Используй кнопку отмены счёта.", show_alert=True)
                    checked = await fk_check_order_status(oid, for_cancel=True)
                    status = (checked or {}).get("status")
                    if status == "paid":
                        await fk_credit_paid_order(oid, {"user_id": uid, "credits": 0,
                                                       "amount": invoice["amount_rub"]},
                                                   source="manual_check", checked=checked)
                        return await cb.answer("Платёж обрабатывается. Не плати повторно.", show_alert=True)
                    if status not in ("new", "failed", "cancelled"):
                        return await cb.answer("Не удалось проверить оплату. Счёт остаётся открыт.", show_alert=True)
                    await _web_pay_rollback(oid, uid, int(invoice.get("coins_spent") or 0))
                    if (await fk_get_order(oid))["status"] != "cancelled":
                        return await cb.answer("Платёж уже обрабатывается.", show_alert=True)
            if action == "start":
                await state.clear()
                await show(cb.bot, state, uid, {}, "home", message=cb.message)
            elif action in ("menu", "cancel"):
                await state.clear()
                markup = InlineKeyboardMarkup(inline_keyboard=[
                    [_ebtn("eSIM для поездок", "es:start")],
                    [Button(text="‹ Главное меню", callback_data="back_main")]])
                if key == "menu":
                    await cb.message.answer("📶 Связь и путешествия", reply_markup=markup)
                else:
                    await update_card(cb.bot, uid, d["card"],
                                      "📶 Связь и путешествия" if action == "menu" else "Заказ отменён.",
                                      markup)
            elif action.startswith("pay:"):
                await pay(cb, state, d, action.split(":")[1])
            else:
                await show(cb.bot, state, uid, d, action)
        await cb.answer()
    except Exception as exc:
        if isinstance(exc, ValueError) and str(exc) in _ESIM_NOTICES:
            return await cb.answer(str(exc), show_alert=True)
        logging.exception("Не удалось обновить eSIM")
        await cb.answer("Не удалось обновить eSIM. " + RETRY_ADVICE, show_alert=True)


@dp.message(Es.q, F.text, ~F.text.startswith("/"))
async def esim_search(message, state):
    uid = message.from_user.id
    if message.chat.id != uid or await is_blocked(uid):
        return
    async with _locks.setdefault(uid, asyncio.Lock()):
        if await state.get_state() != Es.q.state:
            return
        if not await gift_shop.enabled("esim"):
            return await state.clear()
        d = await state.get_data()
        d["q"] = message.text.strip()[:80]
        try:
            await message.delete()
        except Exception:
            pass
        try:
            await show(message.bot, state, uid, d, "find:0")
        except Exception:
            logging.exception("Ошибка поиска eSIM")
            card = await update_card(message.bot, uid, d["card"],
                                     "🌍 eSIM · Шаг 1 из 4\nНе удалось найти страну. " + RETRY_ADVICE,
                                     InlineKeyboardMarkup(inline_keyboard=[[cb_btn("‹ Назад", "menu")]]))
            await state.update_data(card=card)
