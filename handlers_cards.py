"""Личная покупка ваучера. Тексты и прогресс общие с Mini App."""
import asyncio
import json
import logging
import re
from datetime import datetime, timedelta
from html import escape
from uuid import uuid4
from weakref import WeakValueDictionary

from aiogram import F
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import FSInputFile, InlineKeyboardButton as Button, InlineKeyboardMarkup, WebAppInfo

import gift_cards as cards
import gift_shop
from config import WEBAPP_BASE_URL, dp, webapp_url
from db import get_pool, is_blocked
from emoji_set import eid
from section_cover import ASSETS, show_section

_locks = WeakValueDictionary()


class CardInput(StatesGroup):
    value = State()
    help = State()


def has_pan(text):
    for match in re.finditer(r"(?<![0-9])[0-9](?:[ \t\n\u00a0-]*[0-9]){12,18}(?![0-9])", text or ""):
        digits = [int(n) for n in match[0] if n.isdigit()][::-1]
        if (sum(digits[::2]) + sum(2*n - 9*(n >= 5) for n in digits[1::2])) % 10 == 0:
            return True
    return False


@dp.update.outer_middleware()
async def protect_help(handler, event, data):
    # До трекинга сообщений, пересылки в поддержку и записи переписки.
    message = getattr(event, "message", None) or getattr(event, "edited_message", None)
    if (message and data.get("raw_state") in (CardInput.help.state, CardInput.value.state)
            and has_pan(message.text or message.caption)):
        try:
            await message.delete()
        except Exception:
            pass
        await message.answer("Не присылай номер карты, срок и CVV. Опиши проблему без реквизитов.")
        return
    return await handler(event, data)


def money(n):
    return f"{n:,} ₽".replace(",", " ")


def button(text, data, icon="", style=None):
    return Button(text=text, callback_data="pc:" + data, style=style,
                  icon_custom_emoji_id=eid(icon) if icon else None)


def site(text, url):
    return [[Button(text=text, web_app=WebAppInfo(url=url), style="primary"),
             Button(text="Открыть в браузере", url=url)]]


def screen(text, rows):
    menu = Button(text="Главное меню", callback_data="back_main", icon_custom_emoji_id=eid("p_back"))
    return text, InlineKeyboardMarkup(inline_keyboard=rows + [[menu]])


def back():
    return [button("Вернуться", "home"), Button(text="Отмена", callback_data="back_main")]


def fallback(text=cards.OFF["msg"]):
    return screen(escape(text), [[button("Открыть мою карту", "my")],
                                 [button("Открыть помощь", "help")], back()])


def prices_button():
    return button("Цены и условия", "prices")


async def home(uid, kind="issue"):
    if kind not in cards.KINDS:
        raise ValueError
    has = await cards.has_card(await get_pool(), uid)
    if kind == "topup" and not has:
        return fallback("Сначала заверши выпуск карты.")
    text = (f"<b>{cards.KINDS[kind]}</b>\nВиртуальная карта для оплаты зарубежных сервисов и подписок."
            if kind == "issue" else "<b>Пополнение карты</b>\nИспользуй ту же почту. Не создавай новую карту, это дороже.")
    rows = []
    try:
        await gift_shop.require_card(uid)
        cfg = await gift_shop.settings()
        sku = await cards.catalog()
        offers = await asyncio.gather(*(cards.offer(n, cfg, sku, kind) for n in cards.PRESETS))
        choices = [button(f"${n} · {money(q[0])}", f"buy:{kind}:{n}") for n, q in zip(cards.PRESETS, offers)]
        text += "\n\nСколько нужно на карте?"
        rows += [choices[:2], choices[2:], [button("Ввести сумму", "custom:" + kind),
                                           button("Подобрать сумму", "suggest:" + kind)]]
    except Exception:
        text += "\n\n" + cards.OFF["msg"]
    if has:
        rows.append([button("Пополнить", "amounts:topup") if kind == "issue" else button("Выпустить новую", "home")])
    rows.append([button("Моя карта", "my", "p_card"), prices_button()])
    if WEBAPP_BASE_URL.startswith("https://"):
        rows.append([Button(text="Открыть в приложении", web_app=WebAppInfo(
            url=webapp_url("/webapp/shop", open=cards.PRODUCT)))])
    return screen(text, rows)


def bullets(items):
    return "\n".join(f"• <b>{escape(r['title'])}</b> · {escape(r['note'])}" for r in items)


async def prices():
    cfg = await gift_shop.settings()
    tx = cards.texts(cfg)
    text = "<b>Цены и условия</b>\nНа карту → цена"
    try:
        for kind, items in (await cards.price_table(cfg)).items():
            text += f"\n\n<b>{cards.KINDS[kind]}</b>\n" + "\n".join(
                f"${r['amount']} → {money(r['price'])}" for r in items)
    except Exception:
        text += "\n" + cards.OFF["msg"]
    text += "\n\n" + bullets(tx["terms"]) + "\nСверено " + tx["checked"]
    return screen(text, [[button("Открыть мою карту", "my")], back()])


def alternative():
    return Button(text="Оплатить по ссылке", callback_data="menu_shop")


def need(data, tx, notice=""):
    return screen(notice + f"<b>Что понадобится</b>\n{cards.KINDS[data['kind']]} · "
                  f"на карту ${data['quantity']} · {money(data['expPrice'])}\n\n" + bullets(tx["need"]) +
                  "\n\n" + tx["citizenship"], [[button("Прочитать условия", "terms:" + data["checkout_id"])],
                                               [alternative()], back()])


def terms(data, tx):
    token = data["checkout_id"]
    rows = [[button("☑ Согласен с условиями" if data["consent"] else "☐ Согласен с условиями", "agree:" + token)]]
    if data["consent"]:
        rows += [[button("Оплатить по СБП", "sbp:" + token, style="success")],
                 [button("Оплатить картой РФ", "card:" + token)]]
        coins = data.get("expCoins", 0)
        if coins:
            rest = data["expPrice"] - coins
            rows += [[button(f"{coins} монет + СБП {money(rest)}" if rest else f"Монетками · {coins}",
                             "coins:" + token, "p_coin")]]
    else:
        rows += [[button("Проверить данные", "need:" + token)]]
    return screen(f"<b>{cards.KINDS[data['kind']]}</b>\nНа карту ${data['quantity']}. "
                  f"К оплате {money(data['expPrice'])}, комиссии включены.\n\n" + bullets(tx["terms"]) +
                  "\nСверено " + tx["checked"] + "\nДля оплаты отметь согласие.",
                  rows + [[alternative()], back()])


def invoice(price, oid, url, notice=""):
    return screen(notice + f"<b>Счёт ждёт оплаты</b>\nК оплате {money(price)}\n" + cards.STATES["wait_pay"][1],
                  [[Button(text="Оплатить", url=cards.payment_url(url), style="success")],
                   [Button(text="Проверить оплату", callback_data=f"check_pay:{oid}")],
                   [button("Открыть мою карту", "my")]])


def pagination(action, page, total, size):
    row = []
    if page:
        row.append(button("Назад", f"{action}:{page-1}"))
    if (page+1)*size < total:
        row.append(button("Дальше", f"{action}:{page+1}"))
    return [row] if row else []


def catalog(cfg, page=0, add=False):
    items = cards.services(cfg)
    action, choose = ("add", "subscribe") if add else ("services", "service")
    choices = [button(item["name"][:24], choose + ":" + item["key"])
               for item in items[page*8:page*8+8]]
    rows = [choices[i:i+2] for i in range(0, len(choices), 2)]
    rows += pagination(action, page, len(items), 8)
    return screen("<b>Добавить подписку</b>" if add else "<b>Что оплачиваем</b>\n" + cards.ACCEPTANCE,
                  rows + [[button("Другой сервис", choose + ":other")], [button("Открыть мою карту", "my")]])


def instruction(cfg, key):
    item = next((v for v in cards.services(cfg) if v["key"] == key), None)
    if not item and key != "other":
        raise ValueError
    text = f"<b>Как оплатить · {escape(cards.service_name(key))}</b>\n\n{cards.INSTRUCTION}\n\n{cards.ACCEPTANCE}"
    rows = []
    if item:
        if item["verified"]:
            text += "\nОплата проверена нами."
        if item["hint"]:
            text += "\n" + item["hint"]
        if item["url"]:
            rows += site("Открыть сайт", item["url"])
        if key == "suno":
            rows += site("Открыть аккаунт", "https://suno.com/account")
    return screen(text, rows + [[button("Добавить подписку", "subscribe:" + key)],
                                [button("Выбрать сервис", "services"), button("Открыть помощь", "help")]])


def help_view(row, topic=""):
    suffix = str(row["id"]) if row and row.get("id") else ""
    support = [Button(text="Написать в поддержку", url=cards.support(row))]
    if topic:
        title, text = cards.TOPICS[topic]
        rows = [[button("Открыть помощь", "help:" + suffix)]]
    else:
        title, text = "Помощь", "Выбери тему."
        choices = [button(title, f"topic:{suffix}:{key}") for key, (title, _) in cards.TOPICS.items()]
        rows = [choices[i:i+2] for i in range(0, len(choices), 2)]
    return screen(f"<b>{title}</b>\n{text}\nНе присылай номер карты, срок и CVV.",
                  rows + [support, [button("Продолжить", "resume:" + suffix) if suffix else button("Вернуться", "home")]])


def guide(row, page):
    cid, kind = row["id"], row["kind"]
    steps = cards.STEPS[kind]
    if page == "code":
        text = "<b>Код готов</b>\nСкопируй его из отдельного защищённого сообщения. Прогресс сохранится."
        rows = [[button("Начать", f"{steps[1]}:{cid}")]]
    else:
        idx = steps.index(page)
        title, note, url = cards.GUIDE[page]
        text = f"<b>Шаг {idx} из {len(steps)-2}. {title}</b>\n\n{note}"
        rows = site("Открыть Rewarble", url)
        rows += [[button("Активировал" if idx == 1 else "Продолжить", f"{steps[idx+1]}:{cid}", style="success")]]
        if idx > 2:
            rows += [[button("Назад", f"{steps[idx-1]}:{cid}")]]
    if not row["activated_at"] and page in steps[:2]:
        rows += [[button("Показать код", f"show:{cid}")]]
    return screen(text, rows + [[button("Открыть помощь", f"help:{cid}"), button("Моя карта", f"my:{cid}")]])


async def account(db, uid, cid=None):
    data = await cards.mine(db, uid)
    text = "<b>Моя карта</b>\nБаланс бот не видит. Проверь его в Rewarble."
    rows = []
    if data["cards"]:
        items = data["cards"]
        i = next((i for i, c in enumerate(items) if c["id"] == cid), 0)
        c = items[i]
        cid = c["id"]
        step = cards.GUIDE[c["step"]][0] if c["step"] in cards.GUIDE else (
            "Выбор сервиса" if c["activated"] else "Код готов")
        text += f"\n{cards.KINDS[c['kind']]} · ${c['amount']} · {step}"
        rows = [[button("Продолжить", f"resume:{cid}")]]
        if c["codeAvailable"]:
            rows[0].append(button("Показать код", f"show:{cid}"))
        nav = [button(title, f"my:{items[j]['id']}") for j, title in ((i-1, "Новее"), (i+1, "Раньше"))
               if 0 <= j < len(items)]
        if nav:
            rows.append(nav)
    else:
        text += "\nВыпущенных карт пока нет."
    if await cards.has_card(db, uid):
        rows += [[button("Пополнить", "amounts:topup"), button("Открыть подписки", "subs")],
                 *site("Открыть карту", cards.STORE)]
    if data["history"]:
        text += "\n\n" + history_lines(data["history"][:3])
        rows += [[button("Открыть историю", "history")]]
    return screen(text, rows + [[prices_button(), button("Помощь", f"help:{cid or ''}")],
                                [button("Выпустить карту", "home")]])


def history_lines(items):
    return "\n".join(f"{r['date'][:10]} · {cards.KINDS[r['kind']]} · ${r['amount']} · "
                     f"{cards.STATES[r['state']][0]}" for r in items)


async def records(db, uid, action, page):
    data = await cards.mine(db, uid)
    if action == "history":
        items = data["history"]
        chunk = items[page*5:page*5+5]
        text = history_lines(chunk) or "Заказов пока нет."
        rows = [[button(f"Открыть заказ {i+1}", "order:" + r["orderId"])] for i, r in enumerate(chunk)]
        rows += pagination(action, page, len(items), 5)
    else:
        items = data["subscriptions"]
        text, rows = "Подписок пока нет. Добавь первую.", []
        if items:
            item = items[page]
            text = f"<b>{escape(item['name'])}</b> · ${item['price']} · {item['renewal']}\nНапоминание за 3 дня."
            label, switch = ("Не напоминать", "off") if item["remind"] else ("Напоминать", "on")
            rows = [[button(label, f"{switch}:{item['id']}"), button("Удалить", f"remove:{item['id']}")]]
            rows += pagination(action, page, len(items), 1)
        rows += [[button("Добавить подписку", "add")]]
    return screen(text, rows + [[button("Моя карта", "my")]])


def editable(message):
    date = getattr(message, "date", None)
    return not isinstance(date, datetime) or datetime.now(date.tzinfo) - date < timedelta(hours=48)


async def update(bot, uid, mid, view, oid=None):
    text, markup = view
    args = dict(chat_id=uid, caption=text, reply_markup=markup, parse_mode="HTML")
    if mid:
        try:
            await bot.edit_message_caption(message_id=mid, **args)
            return mid
        except Exception as exc:
            if "message is not modified" in str(exc).lower():
                return mid
            logging.info("Payment card edit: %s", type(exc).__name__)
    sent = await bot.send_photo(photo=FSInputFile(ASSETS / "cover_payment_card.png"), **args)
    if oid:
        await (await get_pool()).execute(
            "UPDATE giftapi_orders SET fields_json=jsonb_set(fields_json,'{card}',$3::jsonb) "
            "WHERE fk_order_id=$1 AND user_id=$2 AND product='payment_card'",
            oid, uid, json.dumps(dict(chat=uid, msg=sent.message_id)))
    return sent.message_id


async def allowed(uid, chat):
    return uid == chat and uid > 0 and not await is_blocked(uid) and await gift_shop.card_access(uid)


async def start(message, uid, edit=False):
    if not await allowed(uid, message.chat.id):
        return await message.answer(cards.UNAVAILABLE)
    await show_section(message, cards.PRODUCT, *await home(uid), edit=edit and editable(message))


async def order_card(bot, row, head, status):
    uid, oid = row["user_id"], row["fk_order_id"]
    if not await allowed(uid, uid):
        return False
    details = json.loads(row["fields_json"])
    target = details.get("card", {})
    mid = target.get("msg") if target.get("chat") == uid else None
    created = row.get("created_at")
    if created and datetime.now(created.tzinfo) - created >= timedelta(hours=48):
        mid = None
    db = await get_pool()
    info = await cards.order(db, uid, oid)
    if not info["ok"]:
        return False
    if info["state"] == "done":
        card = await cards.owned(db, uid, info["cardId"])
        if not card:
            return False
        if card["activated_at"] or details.get("channel") == "app":
            # В приложении код открывается по запросу. Автоотправка заняла бы лимит показа.
            view = await account(db, uid, card["id"])
        else:
            result = await cards.reveal(db, uid, card["id"], bot)
            view = guide(card, "code") if result["ok"] else fallback(result["msg"])
    else:
        from common import _order_ref_line
        view = status_view(info, oid, await _order_ref_line(oid))
    await update(bot, uid, mid, view, oid)
    return True


def status_view(info, oid, ref=""):
    if not info["ok"]:
        return fallback(info["msg"])
    rows = []
    if info["url"]:
        rows += [[Button(text="Оплатить", url=info["url"])]]
    if info["cardId"]:
        rows += [[button("Продолжить", f"resume:{info['cardId']}")]]
    elif info["state"] not in ("closed", "refunded"):
        rows += [[Button(text="Проверить оплату", callback_data=f"check_pay:{oid}")]]
    return screen(f"<b>{info['title']}</b>\n{info['text']}\n{escape(ref or 'Заказ ' + oid)}",
                  rows + [[button("Моя карта", "my"), button("Помощь", "help")]])


async def confirm(state, uid, mid, n, kind="issue", notice=""):
    await gift_shop.require_card(uid)
    if kind == "topup" and not await cards.has_card(await get_pool(), uid):
        return fallback("Сначала заверши выпуск карты.")
    cfg = await gift_shop.settings()
    price, *_ = await cards.offer(n, cfg, kind=kind)
    tx = cards.texts(cfg)
    data = dict(uid=uid, mid=mid, quantity=n, kind=kind, expPrice=price, checkout_id=uuid4().hex,
                termsVersion=tx["termsVersion"], consent=False, reviewed=False)
    await state.clear()
    await state.update_data(pc=data)
    return need(data, tx, notice)


async def checkout_step(state, uid, mid, action, token):
    data = (await state.get_data()).get("pc", {})
    if (data.get("uid"), data.get("mid"), data.get("checkout_id")) != (uid, mid, token):
        return
    tx = cards.texts(await gift_shop.settings())
    if data["termsVersion"] != tx["termsVersion"]:
        return await confirm(state, uid, mid, data["quantity"], data["kind"], "Условия изменились.\n")
    if action in ("need", "terms", "agree"):
        if action == "agree" and not data["reviewed"]:
            return
        data.update(reviewed=action != "need", consent=action == "agree" and not data["consent"],
                    expCoins=min(data["expPrice"], await cards.coins(uid)))
        await state.update_data(pc=data)
        return need(data, tx) if action == "need" else terms(data, tx)
    if not data["consent"]:
        return terms(data, tx) if data["reviewed"] else need(data, tx)
    coins = data.get("expCoins", 0) if action == "coins" else 0
    if action == "coins" and not coins:
        return terms(data, tx)
    method = ("coins" if coins == data["expPrice"] else "sbp") if coins else action
    result = await gift_shop.checkout(uid, dict(data, product=cards.PRODUCT, method=method, useCoins=bool(coins),
                                                expCoins=coins), card=dict(chat=uid, msg=mid))
    if result.get("error") in ("stale", "consent", "price_changed"):
        return await confirm(state, uid, mid, data["quantity"], data["kind"], "Проверь условия и сумму.\n")
    if not result["ok"]:
        return fallback(result["msg"])
    await state.set_data(dict(oid=result["orderId"]))
    if not result.get("paid") and result.get("url"):
        return invoice(result["rest"], result["orderId"], result["url"],
                       f"Списали {coins} монет. Не оплатишь за сутки, вернём их.\n" if coins else "")
    if coins and not result["rest"]:
        info = await cards.order(await get_pool(), uid, result["orderId"])
        if info["ok"] and info["state"] != "done":  # готовый код уже показала выдача
            return status_view(info, result["orderId"])


async def personal(uid, page, arg, bot=None):
    db = await get_pool()
    cid = cards.identifier(int(arg)) if arg else None
    row = await cards.owned(db, uid, cid)
    if (cid and not row) or (row and row["uid"] != uid):
        return fallback(cards.MISSING["msg"])
    if page == "my":
        return await account(db, uid, cid)
    if page == "help" or page in cards.TOPICS:
        return help_view(row if cid else await cards.support_context(db, uid), "" if page == "help" else page)
    if not row:
        return fallback(cards.MISSING["msg"])
    if page == "show":
        if not bot:
            return fallback()
        result = await cards.reveal(db, uid, cid, bot)
        if not result["ok"]:
            return fallback(result["msg"])
        page = "resume"
    if page == "resume":
        page = row["step"] if row["step"] not in ("p1", "p2") else "use"
    else:
        result = await cards.advance(db, uid, cid, page)
        if not result["ok"]:
            return fallback(result["msg"])
    if page == "use":
        return catalog(await gift_shop.settings())
    return guide(row, page)


async def ask(state, mid, action, arg, **kw):
    await state.clear()
    await state.set_state(CardInput.value)
    await state.update_data(pc_mid=mid, action=action, arg=arg, **kw)
    prompt = {"custom": "Введи целую сумму от 10 до 200 долларов.",
              "suggest": "Введи цену подписки в долларах. Учту запас и при пополнении обслуживание.",
              "subscribe": "Введи цену подписки в долларах, например 9.99.",
              "date": "Введи дату следующей оплаты, например 26.01.2027."}
    choices = []
    if action == "suggest" and arg in cards.KINDS:
        choices = [[button(f"${n}", f"suggested:{arg}:{n}") for n in cards.PRESETS]]
    return screen(prompt[action], choices + [back()])


async def recommend(state, uid, mid, kind, price):
    cfg = await gift_shop.settings()
    n = cards.suggested(price, kind, cfg)
    note = f"Подписка ${price} и запас ${cfg['cardReserve']}"
    if kind == "topup":
        note += f", обслуживание за прошлый месяц ${cfg['cardMonthly']}"
    return await confirm(state, uid, mid, n, kind, note + f". Рекомендую ${n}.\n\n")


async def dispatch(cb, state, uid, mid, action, arg):
    if action in ("terms", "need", "agree", "sbp", "card", "coins"):
        return await checkout_step(state, uid, mid, action, arg)
    await state.clear()
    if action == "home":
        await start(cb.message, uid, edit=True)
        return
    if action == "amounts":
        return await home(uid, arg)
    if action == "prices":
        return await prices()
    if action in ("custom", "suggest", "subscribe"):
        return await ask(state, mid, action, arg)
    if action == "suggested":
        kind, raw = arg.split(":")
        return await recommend(state, uid, mid, kind, cards.subscription_price(raw))
    if action == "buy":
        kind, sep, n = arg.partition(":")
        return await confirm(state, uid, mid, cards.amount(n if sep else arg), kind if sep else "issue")
    if action in ("add", "services"):
        return catalog(await gift_shop.settings(), int(arg or 0), action == "add")
    if action == "service":
        return instruction(await gift_shop.settings(), arg)
    if action in ("subs", "history"):
        return await records(await get_pool(), uid, action, int(arg or 0))
    if action == "order":
        return status_view(await cards.order(await get_pool(), uid, arg), arg)
    if action == "remove":
        return screen("Удалить подписку из напоминаний?", [[button("Удалить", f"delete:{int(arg)}")], back()])
    if action in ("on", "off", "delete"):
        db = await get_pool()
        result = await cards.subscription(db, uid, "sub_del" if action == "delete" else "sub_remind",
                                          dict(id=int(arg), on=action == "on"))
        return await records(db, uid, "subs", 0) if result["ok"] else fallback(result["msg"])
    if action in ("help", "topic"):
        await state.set_state(CardInput.help)
        if action == "topic":
            arg, action = arg.split(":", 1)
            if action not in cards.TOPICS:
                raise ValueError
    return await personal(uid, action, arg, cb.bot)


async def render(bot, uid, mid, view, state, oid=None):
    sent = await update(bot, uid, mid, view, oid)
    if sent != mid:
        data = await state.get_data()
        if "pc" in data:
            await state.update_data(pc=dict(data["pc"], mid=sent))
        if "pc_mid" in data:
            await state.update_data(pc_mid=sent)


@dp.callback_query(F.data.startswith("pc:"))
async def card_callback(cb, state):
    uid = cb.from_user.id
    try:
        ok = cb.message and await allowed(uid, cb.message.chat.id)
    except Exception:
        ok = False
    if not ok:
        return await cb.answer(cards.UNAVAILABLE, show_alert=True)
    await cb.answer()
    mid = cb.message.message_id
    action, _, arg = cb.data[3:].partition(":")
    target = mid if editable(cb.message) else None
    async with _locks.setdefault(uid, asyncio.Lock()):
        try:
            view = await dispatch(cb, state, uid, mid, action, arg)
            if view:
                oid = (await state.get_data()).get("oid") if action in ("sbp", "card", "coins") else None
                await render(cb.bot, uid, target, view, state, oid)
        except Exception as exc:
            logging.warning("Payment card callback: %s", type(exc).__name__)
            await update(cb.bot, uid, target, fallback())


@dp.message(CardInput.value, F.text, ~F.text.startswith("/"))
async def custom_amount(message, state):
    uid = message.from_user.id
    if not await allowed(uid, message.chat.id):
        await state.clear()
        return await message.answer(cards.UNAVAILABLE)
    data = await state.get_data()
    mid, action, arg = data["pc_mid"], data["action"], data["arg"]
    raw = message.text.strip()
    try:
        if action == "custom":
            view = await confirm(state, uid, mid, cards.amount(raw), arg)
        elif action == "date":
            raw = datetime.strptime(raw, "%d.%m.%Y").date().isoformat()
            result = await cards.subscription(await get_pool(), uid, "sub_add",
                                              dict(service=arg, renewal=raw, price=data["price"]))
            if not result["ok"]:
                raise ValueError
            await state.clear()
            view = await records(await get_pool(), uid, "subs", 0)
        else:
            price = cards.subscription_price(raw.replace(",", "."))
            if action == "subscribe":
                view = await ask(state, mid, "date", arg, price=str(price))
            else:
                view = await recommend(state, uid, mid, arg, price)
    except ValueError:
        view = screen("Проверь дату или сумму. Нужна сумма до $200 с запасом. Попробуй ещё раз.", [back()])
    except Exception:
        view = fallback()
    await render(message.bot, uid, mid, view, state)


async def check_payment(cb, order, oid):
    from common import fk_check_order_status, fk_credit_paid_order
    uid = cb.from_user.id
    if order["user_id"] != uid or not await allowed(uid, cb.message.chat.id):
        return
    db = await get_pool()
    info = await cards.order(db, uid, oid)
    if info.get("state") == "wait_pay":
        check = await fk_check_order_status(oid)
        if (check or {}).get("status") == "paid":
            await fk_credit_paid_order(oid, dict(user_id=uid, credits=0, amount=order["amount_rub"]),
                                       source="manual_check", checked=check)
            return
    await update(cb.bot, uid, cb.message.message_id if editable(cb.message) else None, status_view(info, oid))
