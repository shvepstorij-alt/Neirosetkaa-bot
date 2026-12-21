"""Telegram storefront and owner controls for GiftAPI."""
import asyncio
import logging
from uuid import uuid4
from weakref import WeakValueDictionary

from aiogram import F
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import InlineKeyboardButton as Button, InlineKeyboardMarkup

from config import ADMIN_ID, dp
from db import get_coins, get_pool, is_blocked
import gift_orders
import gift_shop
from giftapi import username, quantity, steam_login


class GiftInput(StatesGroup):
    recipient = State()
    number = State()
    setting = State()


def kb(*rows):
    return InlineKeyboardMarkup(inline_keyboard=[
        [Button(text=t, callback_data=d) for t, d in row] for row in rows])


def start_screen(product, name):
    if product == "steam":
        return ("🎮 Пополнить Steam · СНГ\n\nОткрой Steam → Профиль → Об аккаунте. "
                "Скопируй логин для входа. Ник и почта не подходят. Пароль не нужен.\n\n"
                "Деньги поступят на кошелёк Steam за 1–5 минут после оплаты.",
                kb([("Ввести логин", "gft:other:steam")], [("← Магазин", "menu_shop")]))
    title = "⭐ Telegram Stars" if product == "stars" else "💎 Telegram Premium"
    rows = []
    try:
        rows.append([(f"Себе @{username(name)}", f"gft:self:{product}")])
    except ValueError:
        pass
    rows.extend([[("Другому — ввести @username" if rows else "Ввести @username", f"gft:other:{product}")],
                 [("← Магазин", "menu_shop")]])
    return f"{title}\nВыдаётся автоматически за 1–2 минуты.\n\nКому отправить?", kb(*rows)


_state_locks = WeakValueDictionary()
_STALE = "Этот выбор устарел. Проверь получателя и начни заказ заново."


def _state_lock(state):
    return _state_locks.setdefault(state.key, asyncio.Lock())


def _preview_line(item, rate_note, currency="RUB", short=False):
    if "pay" not in item:
        return f"{item['rub']} ₽"
    return gift_shop.steam_line(item["rub"], item["pay"], item["usd"], rate_note,
                                currency=currency, estimate=item.get("estimate"), short=short)


def _steam_summary(snapshot):
    return gift_shop.steam_line(snapshot["quantity"], snapshot["expPrice"], snapshot["amount"],
                                snapshot.get("rate_note"), currency=snapshot["currency"],
                                estimate=snapshot["expEstimate"])


async def steam_menu(name=None, currency="RUB", token=None):
    options = await gift_shop._steam_options(await gift_shop.settings(), currency=currency)
    if not name and options["presets"] and not any("pay" in item for item in options["presets"]):
        return start_screen("steam", None)
    heading = f"🎮 {name} · {currency}" if name else "🎮 Пополнить Steam · СНГ\nЗачисление за 1–5 минут после оплаты."
    lines = [heading, f"На сколько пополнить Steam? От {options['min']} до {options['max']} ₽."]
    rows = []
    action = f"gft:pick:steam:{token}" if token else "gft:preview:steam"
    for item in options["presets"]:
        line = _preview_line(item, options.get("rate_note"), currency)
        if "pay" in item:
            lines.append(line)
        rows.append([(_preview_line(item, None, currency, short=True), f"{action}:{item['rub']}")])
    rows.append([("Своя сумма", f"gft:custom:steam:{token}" if token else "gft:preview:steam:custom")])
    rows.append([("Начать заново", "gft:start:steam") if token else ("← Магазин", "menu_shop")])
    return "\n\n".join(lines), kb(*rows)


async def steam_recipient(message, state, n):
    item = await gift_shop._steam_options(await gift_shop.settings(), count=n)
    async with _state_lock(state):
        await state.set_state(GiftInput.recipient)
        await state.set_data(dict(product="steam", selection={"quantity": item["rub"], "pay": item.get("pay")}))
    await message.answer(
        _preview_line(item, item.get("rate_note")) + "\n\nОткрой Steam → Профиль → Об аккаунте. "
        "Пришли логин для входа без пароля. Ник и почта не подходят.",
        reply_markup=kb([("Изменить сумму", "gft:start:steam")]))


async def choose(message, state, product, name, *, selection=None):
    if product == "steam":
        if not await gift_shop.enabled(product):
            raise ValueError("Пополнение Steam временно недоступно.")
        token = uuid4().hex
        async with _state_lock(state):
            await state.set_state(None)
            await state.set_data(dict(product=product, username=name, token=token, **(selection or {})))
        buttons = [(text, f"gft:currency:steam:{token}:{code}") for code, text in (
            ("RUB", "₽ Рубль"), ("KZT", "₸ Тенге"), ("UAH", "₴ Гривна"), ("USD", "$ Доллар"))]
        return await message.answer(f"Логин Steam · {name}\nВыбери валюту кошелька.\n\n{gift_shop.STEAM_CURRENCY_HINT}",
                                    reply_markup=kb(buttons[:2], buttons[2:], [("Изменить логин", "gft:start:steam")]))
    offers = await gift_shop.offers(product, name)
    token = uuid4().hex
    async with _state_lock(state):
        await state.set_state(None)
        await state.set_data(dict(product=product, username=name, token=token))
    stars = product == "stars"
    buttons = [(f"{n} {'⭐' if stars else 'мес.'} · {v[0]} ₽", f"gft:pick:{product}:{token}:{n}")
               for n, v in offers.items()]
    step = 2 if stars else 1
    rows = [buttons[i:i+step] for i in range(0, len(buttons), step)]
    if stars:
        rows.append([("Своё количество", f"gft:custom:{product}:{token}")])
    rows.append([("Изменить получателя", f"gft:start:{product}")])
    await message.answer(f"Получатель @{name}\n" + ("Сколько звёзд отправить?" if stars
                         else "На какой срок подарить Premium?"), reply_markup=kb(*rows))


async def confirm(message, uid, state, data, n, *, refreshed=None):
    product, name = data["product"], data["username"]
    if refreshed is None:
        options = {"currency": data["currency"]} if product == "steam" else {}
        items = await gift_shop.offers(product, name, n, exact=True, **options)
        n, offer = next(iter(items.items()))
        price = offer[0]
        if product == "steam":
            amount, estimate = offer[2]["amount"], gift_shop.steam_estimate(offer[2])
            rate_note = offer[2]["rate_note"]
    else:
        price, amount, estimate = refreshed["price"], refreshed["amount"], refreshed["estimate"]
        rate_note = refreshed.get("rate_note", "")
    coins = min(price, int(await get_coins(uid)))
    token = uuid4().hex
    async with _state_lock(state):
        current = await state.get_data()
        if not data.get("token") or current != data:
            raise ValueError(_STALE)
        await state.set_state(None)
        snapshot = dict(product=product, username=name, quantity=n, expPrice=price,
                        expCoins=coins, checkout_id=token)
        if product == "steam":
            snapshot.update(currency=data["currency"], amount=amount, expEstimate=estimate, rate_note=rate_note)
        await state.set_data(dict(token=token, confirmation=snapshot, **snapshot))
    prefix = f"gft:pay:{product}:{token}:"
    rows = [[("⚡ СБП", prefix+"sbp"), ("💳 Картой", prefix+"card")]]
    if coins > 0:
        text = f"🪙 {coins} монеток" + (f" + СБП {price-coins} ₽" if price > coins else "")
        rows.append([(text, prefix+("mixed" if price > coins else "coins"))])
    rows.append([("Изменить заказ", f"gft:start:{product}")])
    if product == "steam":
        notice = "Цена обновилась.\n" if data.get("pay") not in (None, price) else ""
        return await message.answer(
            f"🎮 Steam · логин {name}\n{notice}{_steam_summary(snapshot)}\n"
            f"{gift_shop.STEAM_NOTE}\n\nПроверь логин и выбери способ оплаты.",
            reply_markup=kb(*rows))
    item = f"{n} ⭐" if product == "stars" else f"Premium {n} мес."
    await message.answer(f"Получатель @{name} · {item} · {price} ₽\n\n"
                         "Проверь имя получателя и выбери способ оплаты.", reply_markup=kb(*rows))


@dp.callback_query(F.data.startswith("gft:"))
async def gift_callback(cb, state):
    _, action, product, *args = cb.data.split(":")
    uid, message = cb.from_user.id, cb.message
    if await is_blocked(uid) or not await gift_shop.enabled(product):
        await cb.answer("Услуга недоступна. Открой магазин заново.", show_alert=True)
        return
    await cb.answer()
    try:
        if action == "start":
            async with _state_lock(state):
                await state.clear()
            text, markup = await steam_menu() if product == "steam" else start_screen(product, cb.from_user.username)
            return await message.answer(text, reply_markup=markup)
        if action == "preview" and product == "steam":
            if args[0] != "custom":
                return await steam_recipient(message, state, args[0])
            low, high = gift_shop.steam_limits(await gift_shop.settings())
            async with _state_lock(state):
                await state.set_state(GiftInput.number)
                await state.set_data(dict(product=product))
            return await message.answer(f"Введи целую сумму пополнения от {low} до {high} ₽.",
                                        reply_markup=kb([("Начать заново", "gft:start:steam")]))
        if action == "other":
            async with _state_lock(state):
                await state.set_state(GiftInput.recipient)
                await state.set_data(dict(product=product))
            prompt = "Пришли логин Steam без пароля." if product == "steam" else "Пришли @username получателя одним сообщением."
            return await message.answer(prompt,
                                        reply_markup=kb([("← Назад", f"gft:start:{product}")]))
        if action == "self" and product != "steam":
            return await choose(message, state, product, username(cb.from_user.username))
        data = await state.get_data()
        if not args or data.get("token") != args[0] or data.get("product") != product:
            raise ValueError(_STALE)
        if action == "currency" and product == "steam":
            token = uuid4().hex
            if args[1] not in gift_shop.CURRENCIES:
                raise ValueError(_STALE)
            async with _state_lock(state):
                if await state.get_data() != data:
                    raise ValueError(_STALE)
                data = dict(data, currency=args[1], token=token)
                await state.set_data(data)
            if data.get("quantity"):
                return await confirm(message, uid, state, data, data["quantity"])
            text, markup = await steam_menu(data["username"], args[1], token)
            return await message.answer(text, reply_markup=markup)
        if action == "custom":
            await state.set_state(GiftInput.number)
            if product == "steam":
                low, high = gift_shop.steam_limits(await gift_shop.settings())
                return await message.answer(f"Введи целую сумму пополнения от {low} до {high} ₽.",
                                            reply_markup=kb([("Начать заново", "gft:start:steam")]))
            return await message.answer("Сколько звёзд отправить? Введи число от 50 до 10 000.",
                                        reply_markup=kb([("← Назад", f"gft:start:{product}")]))
        if action == "pick":
            n = args[1] if product == "steam" else quantity(product, args[1])
            return await confirm(message, uid, state, data, n)
        if action == "pay":
            method = args[1]
            use_coins = method in ("mixed", "coins")
            async with _state_lock(state):
                snapshot = data.get("confirmation")
                if (not snapshot or snapshot.get("checkout_id") != args[0]
                        or any(data.get(k) != v for k, v in snapshot.items())
                        or await state.get_data() != data):
                    raise ValueError(_STALE)
                # Consume before any payment I/O. Only this marker may be replaced on repricing.
                marker = dict(product=product, username=data["username"], token=uuid4().hex)
                if product == "steam":
                    marker["currency"] = data["currency"]
                await state.set_data(marker)
            result = await gift_shop.checkout(uid, dict(
                snapshot, method="sbp" if method == "mixed" else method, useCoins=use_coins,
                expCoins=snapshot["expCoins"] if use_coins else 0))
            if not result["ok"]:
                if product == "steam" and result.get("error") == "invalid_amount":
                    async with _state_lock(state):
                        if await state.get_data() != marker:
                            raise ValueError(_STALE)
                        await state.set_state(GiftInput.number)
                    return await message.answer(
                        f"{result['msg']}\nПришли сумму пополнения от {result['min']} до {result['max']} ₽.",
                        reply_markup=kb([("Начать заново", "gft:start:steam")]))
                if result.get("error") not in ("price_changed", "stale"):
                    raise ValueError(result["msg"])
                await message.answer(result["msg"])
                return await confirm(message, uid, state, marker, data["quantity"],
                                     refreshed=result if product == "steam" else None)
            if result["paidByCoins"] or result.get("paid"):
                return
            if not result["url"]:
                return await message.answer(result.get("msg") or "Счёт создаётся. Проверь «Мои покупки», не плати повторно.")
            oid = result["orderId"]
            markup = InlineKeyboardMarkup(inline_keyboard=[
                [Button(text=f"Оплатить {result['rest']} ₽", url=result["url"])],
                [Button(text="Проверить оплату", callback_data=f"check_pay:{oid}")]])
            target = f"Получатель @{data['username']}"
            if product == "steam":
                target = f"🎮 Steam · логин {data['username']}\n{_steam_summary(snapshot)}\n{gift_shop.STEAM_NOTE}"
            sent = await message.answer(f"{target}\nОплати счёт по кнопке. "
                                        "После оплаты пришлём статус сюда.", reply_markup=markup)
            await (await get_pool()).execute("UPDATE fk_orders SET client_msg_id=$2 WHERE order_id=$1",
                                            oid, sent.message_id)
    except ValueError as e:
        await message.answer(str(e), reply_markup=kb([("Начать заново", f"gft:start:{product}")]))
    except Exception as e:
        logging.warning("GiftAPI checkout: %s", type(e).__name__)
        await message.answer("Не получилось проверить заказ. Загляни в «Мои покупки» перед повтором.",
                             reply_markup=kb([("Мои покупки", "profile_history")], [("Магазин", "menu_shop")]))


@dp.message(GiftInput.recipient, F.text, ~F.text.startswith("/"))
@dp.message(GiftInput.number, F.text, ~F.text.startswith("/"))
async def gift_input(message, state):
    data = await state.get_data()
    uid = message.from_user.id
    if await is_blocked(uid):
        return
    try:
        if await state.get_state() == GiftInput.recipient.state:
            parse = steam_login if data["product"] == "steam" else username
            await choose(message, state, data["product"], parse(message.text), selection=data.get("selection"))
        else:
            n = message.text.strip()
            if data["product"] == "steam" and not data.get("username"):
                return await steam_recipient(message, state, n)
            await confirm(message, uid, state, data, n if data["product"] == "steam" else quantity(data["product"], n))
    except ValueError as e:
        await message.answer(str(e))
    except Exception:
        await message.answer("Цены пока недоступны. Попробуй позже.", reply_markup=kb([("Магазин", "menu_shop")]))


async def payment_status(cb, order, oid):
    from common import fk_check_order_status, fk_credit_paid_order
    if order["status"] == "pending":
        status = await fk_check_order_status(oid)
        if (status or {}).get("status") == "failed":
            return await cb.message.answer("Платёж не подтверждён. Если деньги списались, "
                                           "не плати повторно и напиши в поддержку.")
        if (status or {}).get("status") == "paid":
            await fk_credit_paid_order(oid, {"user_id": cb.from_user.id, "credits": 0,
                                             "amount": order["amount_rub"]}, source="manual_check")
    row = await (await get_pool()).fetchrow("SELECT * FROM giftapi_orders WHERE fk_order_id=$1", oid)
    if row:
        status = row["status"]
        fresh = await (await get_pool()).fetchval("SELECT status FROM fk_orders WHERE order_id=$1", oid)
        if row["payment_review_at"]:
            msg = "Платёж на проверке. Не плати повторно, мы напишем сюда."
        elif status in ("pending", "cancelled") and fresh not in (None, "pending", "paid"):
            msg = "Счёт закрыт, оплата по нему больше не принимается. Оформи заказ заново."
        elif status == "pending":
            msg = "Платёж пока не виден. Проверь через минуту."
        else:
            msg = gift_orders.stage(status)[1]
        if row["product"] == "steam":
            return await gift_orders.client_card(row, "🎮 Пополнение Steam", msg)
        await cb.message.answer(f"{gift_orders.title(row)}\n{msg}", reply_markup=kb([("Мои покупки", "profile_history")]))


FIELDS = {"rate": "Общий курс с NS.Gifts, ₽", "markup": "Общая наценка, %",
          "stars": "Наценка Stars, %", "premium": "Наценка Premium, %", "threshold": "Порог баланса, $",
          "steam": "Наценка Steam, %", "steamAdj": "Поправка к курсу Steam, %",
          "steamMin": "Минимум Steam, ₽", "steamMax": "Максимум Steam, ₽",
          "esim": "Наценка eSIM, %", "esimMinMargin": "Минимальная наценка eSIM, ₽",
          "esimPopular": "Популярные eSIM"}


async def owner_menu(message):
    cfg = await gift_shop.settings()
    try:
        info = await gift_shop.diagnostics("balance")
    except Exception:
        info = "Баланс недоступен. Проверь подключение."
    rows = [[(f"{text} · {cfg[k] or 'общая'}", "adm_gft:set:"+k)] for k, text in FIELDS.items()]
    for key in (*PRESETS, "esim", "esimNotify"):
        on = cfg[key+"On"] == "1"
        name = {"esim": "eSIM", "esimNotify": "Уведомления eSIM"}.get(key, key.title())
        rows.append([(name + (" · 🟢 вкл" if on else " · ⚪ выкл"),
                      f"adm_gft:switch:{key}:{int(not on)}")])
    rows.extend([[("Проблемные заказы", "adm_gft:problems")],
                 [("Каталог GiftAPI", "adm_gft:catalog"), ("Проверка связи", "adm_gft:check")],
                 [("🔍 Steam: диагностика", "adm_gft:steam")],
                 [("🔍 eSIM: диагностика", "adm_gft:esim")],
                 [("← Админка", "adm_back")]])
    await message.answer(f"⭐ GiftAPI\n{info}\n{await gift_shop.cbr_info()}\n\nНажми на параметр, чтобы изменить его.", reply_markup=kb(*rows))


@dp.callback_query(F.data.startswith("adm_gft:"))
async def gift_admin(cb, state):
    if cb.from_user.id != ADMIN_ID:
        return await cb.answer()
    _, action, *args = cb.data.split(":")
    await cb.answer()
    await state.clear()
    try:
        if action in ("retry", "close", "refund"):
            return await cb.message.answer(await gift_orders.owner_action(args[0], action))
        if action == "problems":
            after = int(args[0]) if args else 0
            rows = await (await get_pool()).fetch(
                "SELECT * FROM giftapi_orders WHERE status=ANY($1::text[]) AND id>$2 ORDER BY id LIMIT 6",
                gift_orders.PROBLEM_STATUSES, after)
            sent = 0
            for row in rows[:5]:
                sent += int(await gift_orders.admin_card(row))
            nav = [("GiftAPI", "adm_gft:menu")]
            if len(rows) > 5:
                nav.insert(0, ("Дальше →", f"adm_gft:problems:{rows[4]['id']}"))
            text = f"Карточек отправлено — {sent} из {min(5, len(rows))}." if rows else "Проблемных заказов нет."
            return await cb.message.answer(text, reply_markup=kb(nav))
        if action == "switch":
            await gift_shop.save_settings({args[0]+"On": args[1] == "1"})
        if action == "esim":
            info = await gift_shop.diagnostics("esim")
            await state.set_state(GiftInput.setting)
            await state.update_data(key="esimDiag")
            return await cb.message.answer(info+"\n\nВведи код направления, например TH, EU или GLOBAL.",
                                           parse_mode=None, reply_markup=kb([("GiftAPI", "adm_gft:menu")]))
        if action == "set":
            key = args[0]
            await state.set_state(GiftInput.setting)
            await state.update_data(key=key)
            hint = " От 0 до 100." if key in ("markup", *PRESETS) else ""
            if key == "esimPopular":
                hint = " Коды через запятую, например TR,TH,EU,GLOBAL."
            if key == "steamAdj":
                hint = " От −20 до +20."
            if key in PRESETS:
                hint += " Пришли «-», чтобы использовать общую."
            return await cb.message.answer(FIELDS[key]+". Введи значение."+hint,
                                           reply_markup=kb([("Отмена", "adm_gft:menu")]))
        if action in ("catalog", "check", "steam"):
            info = await gift_shop.diagnostics(action)
            page = int(args[0]) if args else 0
            pages = [info[i:i+3600] for i in range(0, len(info), 3600)] or ["Пусто."]
            page = min(max(page, 0), len(pages) - 1)
            nav = [(label, f"adm_gft:{action}:{i}") for label, i in (("←", page-1), ("→", page+1))
                   if 0 <= i < len(pages)]
            return await cb.message.answer(pages[page], parse_mode=None, reply_markup=kb(
                nav + [("GiftAPI", "adm_gft:menu")]))
        await owner_menu(cb.message)
    except ValueError as e:
        await cb.message.answer(str(e))
    except Exception as e:
        logging.warning("GiftAPI admin: %s", type(e).__name__)
        await cb.message.answer("Не удалось проверить данные GiftAPI. Проверь связь и повтори.")


@dp.message(GiftInput.setting, F.text, ~F.text.startswith("/"))
async def gift_admin_value(message, state):
    if message.from_user.id != ADMIN_ID:
        return
    key = (await state.get_data())["key"]
    if key == "esimDiag":
        try:
            info = await gift_shop.diagnostics("esim", message.text)
        except Exception:
            info = "Каталог eSIM недоступен."
        return await message.answer(info, parse_mode=None, reply_markup=kb([("GiftAPI", "adm_gft:menu")]))
    try:
        await gift_shop.save_settings({key: "" if message.text.strip() == "-" else message.text})
    except ValueError as e:
        return await message.answer(str(e))
    await state.clear()
    await owner_menu(message)
