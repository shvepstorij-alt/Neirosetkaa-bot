"""Telegram storefront and owner controls for GiftAPI."""
import asyncio
import json
import logging
from html import escape
from pathlib import Path
from uuid import uuid4
from weakref import WeakValueDictionary

from aiogram import F
from aiogram.fsm.state import State, StatesGroup
from aiogram.methods import EditMessageText, SendMessage
from aiogram.types import FSInputFile, InlineKeyboardButton as Button, InlineKeyboardMarkup, InputMediaPhoto

from config import ADMIN_ID, bot, dp
import config as _cfg
from db import fk_get_order, get_coins, get_pool, is_blocked
import gift_orders
import gift_shop
from giftapi import username, quantity, steam_login


class GiftInput(StatesGroup):
    recipient = State()
    number = State()
    promo = State()
    setting = State()


_TITLES = {"stars": ("gift_stars", "⭐", "Telegram Stars"), "premium": ("gift_premium", "💎", "Telegram Premium"),
           "steam": ("gift_steam", "🎮", "Пополнение Steam")}


def _icon_id(key):
    ids = getattr(_cfg, "UI_EMOJI_IDS", None)
    return ids.get(key, "") if isinstance(ids, dict) else ""


def _emoji(key, fallback):
    eid = _icon_id(key)
    return f'<tg-emoji emoji-id="{eid}">{fallback}</tg-emoji>' if eid else fallback


def _title(product):
    key, emoji, name = _TITLES[product]
    return _emoji(key, emoji) + " " + name
_HINTS = {"stars": "Звёзды придут за 1–2 минуты после оплаты.",
          "premium": "Premium подключится за 1–2 минуты после оплаты.",
          "steam": "Деньги поступят на кошелёк Steam за 1–5 минут после оплаты."}
_COVERS = {key: Path(__file__).with_name("webapp_assets") / f"cover_{key}.png" for key in _TITLES}
_file_ids = {}
_state_locks = WeakValueDictionary()
_STALE = "Этот выбор устарел. Проверь получателя и начни заказ заново."
_RETRY = "Попробуй ещё раз. Если не помогает — отправь /start и начни заново."
PREMIUM_NOTE = ("⚠️ Если у получателя уже есть Premium, сначала дождись, пока он закончится. Иначе новый не подключится.\n\n"
                "📅 Где посмотреть дату: Telegram → «Настройки» → «Telegram Premium». "
                "Если Premium дарим другу, попроси его проверить у себя.")
_PURCHASES = ("🧾 Покупки", "profile_history")
_MAIN = ("‹ Главное меню", "back_main")


def _state_lock(state):
    return _state_locks.setdefault(state.key, asyncio.Lock())


@dp.callback_query.middleware()
async def _leave_gift_input(handler, event, data):
    if (event.data or "").startswith(("menu_", "show_profile", "profile_history", "back_main", "new_main")):
        state = data.get("state")
        if state and await state.get_state() in (GiftInput.recipient.state, GiftInput.number.state,
                                                    GiftInput.promo.state):
            await state.clear()
    return await handler(event, data)


def kb(*rows):
    return InlineKeyboardMarkup(inline_keyboard=[
        [item if isinstance(item, Button) else Button(text=item[0], callback_data=item[1])
         for item in row] for row in rows])


def _nav(back):
    return [("‹ Назад", back), ("Отмена", "back_main")]


def _pairs(buttons):
    return [buttons[i:i+2] for i in range(0, len(buttons), 2)]


def _caption(product, prompt, data=None, *, hint=None, extra=()):
    data = data or {}
    lines = []
    name = data.get("username")
    if name:
        label = "Логин Steam: " if product == "steam" else "Получатель: "
        lines.append(f"{label}<code>{'' if product == 'steam' else '@'}{escape(name)}</code>")
    if data.get("currency"):
        lines.append(f"Валюта кошелька: <b>{escape(data['currency'])}</b>")
    n = data.get("quantity")
    if n:
        if product == "steam":
            value = data.get("expEstimate") if data.get("currency", "RUB") != "RUB" else None
            lines.append(f"Сумма Steam: <b>{escape(value or f'≈ {n} ₽')}</b>")
            if data.get("amount") and data.get("currency") != "USD":
                usd = gift_shop._num(data["amount"], 2)
                note = data.get("rate_note") or ""
                lines.append(escape(f"≈ {usd} $" + (f" · {note}" if note and "ЦБ" not in note else "")))
        elif product == "stars":
            lines.append(f"Количество: <b>{escape(str(n))} ⭐</b>")
        else:
            lines.append(f"Срок: <b>{escape(str(n))} мес.</b>")
    if data.get("promo") and data.get("percent"):
        lines.append(f"Промокод: <b>{escape(data['promo'])}</b> · скидка {data['percent']} %")
    price = data.get("expPrice", data.get("pay"))
    if price is not None:
        due = data.get("rest", price)
        if due < price:
            lines.append(f"Монетками: <b>{price-due}</b>")
        lines.append(f"К оплате: <b>{escape(str(due))} ₽</b>")
    parts = [f"<b>{_title(product)}</b>"]
    if lines:
        parts.append("<blockquote>" + "\n".join(lines) + "</blockquote>")
    parts.extend([escape(prompt), f"<i>{escape(hint or _HINTS[product])}</i>"])
    if len("\n\n".join(parts)) > 1024:
        # Long provider notes must not break the HTML or hide the order status.
        return "\n\n".join((parts[0], escape(prompt[:120]), f"<i>{_HINTS[product]}</i>"))
    # Drop optional previews as whole lines, never cut HTML tags or entities.
    for line in extra:
        if len("\n\n".join(parts)) + len(escape(line)) + 2 <= 1024:
            parts.insert(-1, escape(line))
    return "\n\n".join(parts)


async def _photo(product, send, caption, markup, **kwargs):
    path = _COVERS[product]
    cached = _file_ids.get(product)
    for photo in (cached, FSInputFile(path) if path.is_file() else None):
        if not photo:
            continue
        try:
            sent = await send(photo=photo, caption=caption, parse_mode="HTML", reply_markup=markup, **kwargs)
        except Exception as exc:
            logging.warning("Gift cover %s: %s", product, type(exc).__name__)
            _file_ids.pop(product, None)
            continue
        if sent.photo:
            _file_ids[product] = sent.photo[-1].file_id
        return sent


async def _update_card(client, uid, card, product, caption, markup, *, message=None, oid=None):
    kwargs = dict(reply_markup=markup, parse_mode="HTML")
    if card and card.get("chat") == uid and card.get("msg"):
        target = dict(chat_id=uid, message_id=card["msg"])
        try:
            if card.get("photo", True):
                await client.edit_message_caption(caption=caption, **target, **kwargs)
            else:
                await client.edit_message_text(text=caption, **target, **kwargs)
            return card
        except Exception as exc:
            if "message is not modified" in str(exc).lower():
                return card
            logging.info("Gift card edit %s: %s", product, type(exc).__name__)
    send = message.answer_photo if message else client.send_photo
    sent = await _photo(product, send, caption, markup, **({} if message else {"chat_id": uid}))
    photo = sent is not None
    if not photo:
        sent = (await message.answer(caption, **kwargs) if message
                else await client.send_message(uid, caption, **kwargs))
    card = {"chat": uid, "msg": sent.message_id, "photo": photo}
    if oid:
        await (await get_pool()).execute(
            "UPDATE giftapi_orders SET fields_json=jsonb_set(fields_json,'{card}',$3::jsonb) "
            "WHERE fk_order_id=$1 AND user_id=$2", oid, uid, json.dumps(card))
    return card


async def _show(message, state, data, caption, markup, *, oid=None):
    card = data.get("card")
    if isinstance(markup, _ShopEntry):
        markup = InlineKeyboardMarkup(inline_keyboard=markup.inline_keyboard)
    updated = await _update_card(message.bot, message.chat.id, card, data["product"], caption, markup,
                                 message=message, oid=oid)
    if updated != card:
        async with _state_lock(state):
            current = await state.get_data()
            if current == data:
                await state.set_data(dict(current, card=updated))
    return updated


class _ShopEntry(InlineKeyboardMarkup):
    """Mark only the entry screens sent directly by the shop and /start handlers."""
    product: str = ""


def _entry(product, *rows):
    return _ShopEntry(product=product, inline_keyboard=kb(*rows).inline_keyboard)


@bot.session.middleware()
async def _shop_entry(make_request, bot, method):
    if not isinstance(method, (SendMessage, EditMessageText)) or not isinstance(method.reply_markup, _ShopEntry):
        return await make_request(bot, method)
    product = method.reply_markup.product
    markup = InlineKeyboardMarkup(inline_keyboard=method.reply_markup.inline_keyboard)
    if isinstance(method, SendMessage):
        sent = await _photo(product, bot.send_photo, method.text, markup, chat_id=method.chat_id)
        if sent:
            return sent
    elif _file_ids.get(product) or _COVERS[product].is_file():
        media = InputMediaPhoto(media=_file_ids.get(product) or FSInputFile(_COVERS[product]),
                                caption=method.text, parse_mode="HTML")
        sent = await bot.edit_message_media(chat_id=method.chat_id, message_id=method.message_id,
                                            media=media, reply_markup=markup)
        if getattr(sent, "photo", None):
            _file_ids[product] = sent.photo[-1].file_id
        return sent
    return await make_request(bot, method.model_copy(update=dict(parse_mode="HTML", reply_markup=markup)))


def start_screen(product, name):
    if product == "steam":
        prompt = ("Открой Steam → Профиль → Об аккаунте. Скопируй логин для входа. "
                  "Ник и почта не подходят. Пароль не нужен.")
        buttons = [("Ввести логин", "gft:other:steam")]
    else:
        prompt = "Кому отправить звёзды?" if product == "stars" else PREMIUM_NOTE + "\n\nКому подарить Premium?"
        buttons = []
        try:
            label = f"Себе @{username(name)}"
            buttons.append((label if len(label) <= 24 else "Себе", f"gft:self:{product}"))
        except ValueError:
            pass
        buttons.append(("Другому" if buttons else "Ввести @username", f"gft:other:{product}"))
    return _caption(product, prompt), _entry(product, buttons, _nav("menu_shop"))


async def steam_menu(name=None, currency="RUB", token=None):
    options = await gift_shop._steam_options(await gift_shop.settings(), currency=currency)
    if not name and options["presets"] and not any("pay" in item for item in options["presets"]):
        return start_screen("steam", None)
    prompt = f"На сколько пополнить Steam? От {options['min']} до {options['max']} ₽."
    buttons, lines = [], []
    action = f"gft:pick:steam:{token}" if token else "gft:preview:steam"
    for item in options["presets"]:
        label = f"{item['rub']} ₽"
        if "pay" in item:
            lines.append(gift_shop.steam_line(item["rub"], item["pay"], item["usd"], options.get("rate_note"),
                                              currency=currency, estimate=item.get("estimate")))
            combined = label + f" → {item['pay']} ₽"
            if len(combined) <= 24:
                label = combined
        buttons.append((label, f"{action}:{item['rub']}"))
    rows = _pairs(buttons)
    rows.append([("Своя сумма", f"gft:custom:steam:{token}" if token else "gft:preview:steam:custom")])
    rows.append(_nav("gft:wallet:steam" if token else "menu_shop"))
    data = dict(username=name, currency=currency) if name else {}
    return _caption("steam", prompt, data, extra=lines), kb(*rows) if token else _entry("steam", *rows)


async def steam_recipient(message, state, n, *, card=None, custom=False):
    item = await gift_shop._steam_options(await gift_shop.settings(), count=n)
    selection = dict(quantity=item["rub"], pay=item.get("pay"), custom=custom)
    data = dict(product="steam", selection=selection, card=card)
    async with _state_lock(state):
        await state.set_state(GiftInput.recipient)
        await state.set_data(data)
    prompt = ("Открой Steam → Профиль → Об аккаунте. Пришли логин для входа без пароля. "
              "Ник и почта не подходят.")
    back = "gft:preview:steam:custom" if custom else "gft:home:steam"
    await _show(message, state, data, _caption("steam", prompt, selection), kb(_nav(back)))


async def choose(message, state, product, name, *, selection=None, card=None, other=False, promo=None):
    if product == "steam":
        if not await gift_shop.enabled(product):
            raise ValueError("Пополнение Steam временно недоступно.")
    else:
        offers = await gift_shop.offers(product, name)
    token = uuid4().hex
    data = dict(product=product, username=name, token=token, card=card, other=other, **(selection or {}))
    if promo:
        data["promo"] = promo
    async with _state_lock(state):
        await state.set_state(None)
        await state.set_data(data)
    if product == "steam":
        buttons = [(text, f"gft:currency:steam:{token}:{code}") for code, text in (
            ("RUB", "₽ Рубль"), ("KZT", "₸ Тенге"), ("UAH", "₴ Гривна"), ("USD", "$ Доллар"))]
        back = "gft:other:steam"
        if selection:
            back = "gft:login:steam"
        prompt = "Выбери валюту кошелька.\n\n" + gift_shop.STEAM_CURRENCY_HINT
    else:
        stars = product == "stars"
        buttons = [(f"{n} {'⭐' if stars else 'мес.'} · {v[0]} ₽", f"gft:pick:{product}:{token}:{n}")
                   for n, v in offers.items()]
        prompt = "Сколько звёзд отправить?" if stars else "На какой срок подарить Premium?"
        back = f"gft:other:{product}" if other else f"gft:home:{product}"
    rows = _pairs(buttons)
    await _show(message, state, data, _caption(product, prompt, data), kb(*rows, _nav(back)))


async def confirm(message, uid, state, data, n, *, refreshed=None, notice="", typed=False):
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
    promo, percent = data.get("promo"), 0
    if promo:
        try:
            percent = await gift_shop.promo_percent(uid, promo, product)
            price = gift_shop.promo_price(price, percent)
        except gift_shop.PromoError as exc:
            promo = None
            notice += f"{exc}. Цена без скидки.\n"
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
        if promo:
            snapshot.update(promo=promo, percent=percent)
        view = dict(token=token, confirmation=snapshot, **snapshot, card=data.get("card"),
                    other=data.get("other"), selection=data.get("selection"), typed=typed or data.get("typed"))
        await state.set_data(view)
    prefix = f"gft:pay:{product}:{token}:"
    rows = [[("⚡ СБП", prefix+"sbp"), ("💳 Картой", prefix+"card")]]
    if coins > 0:
        label = f"🪙 {coins}" + (f" + СБП {price-coins} ₽" if price > coins else " монеток")
        rows.append([(label if len(label) <= 24 else "🪙 Монетки + СБП", prefix+("mixed" if price > coins else "coins"))])
    if product in gift_shop._PROMO_KEYS:
        rows.append([("✕ Убрать промокод", f"gft:unpromo:{product}:{token}") if promo else
                     ("🎟 Промокод", f"gft:promo:{product}:{token}")])
    back = "wallet" if view["selection"] else "amounts"
    if view["typed"]:
        back = "number"
    rows.append(_nav(f"gft:{back}:{product}"))
    if product == "steam":
        if data.get("pay") not in (None, price):
            notice = "Цена обновилась.\n"
        prompt = gift_shop.STEAM_NOTE + "\nПроверь логин и выбери способ оплаты."
    else:
        prompt = "Проверь получателя и выбери способ оплаты."
        if product == "premium":
            prompt += "\n\n" + PREMIUM_NOTE
    await _show(message, state, view, _caption(product, notice + prompt, snapshot), kb(*rows))


def _invoice(data, oid, url, *, notice="", review=False):
    product = data["product"]
    rows = []
    if review:
        rows.append([("К счёту", f"gft:invoice:{product}:{oid}")])
        back = "profile_history:receipt"
        prompt = "Счёт уже создан. Чтобы оплатить заказ, вернись к этому счёту."
    else:
        if url:
            rows.append([Button(text=f"Оплатить {data['rest']} ₽", url=url)])
        rows.append([("Проверить оплату", f"check_pay:{oid}")])
        back = f"gft:bill:{product}:{oid}"
        prompt = "⏳ Ждём оплату" if url else "⏳ Проверяем оплату. Не плати повторно."
    rows.append([("‹ Назад", back), ("Отмена", f"gft:cancel:{product}:{oid}")])
    prompt += "\nПри отмене проверим оплату. Если счёт не оплачен, закроем его и вернём списанные монетки."
    return _caption(product, notice + prompt, data), kb(*rows)


async def _number(message, state, data, *, current=False):
    product = data["product"]
    if product == "steam":
        low, high = gift_shop.steam_limits(await gift_shop.settings())
        prompt = f"Введи целую сумму пополнения от {low} до {high} ₽."
    else:
        raise ValueError("Выбери пакет звёзд из списка.")
    back = "amounts" if data.get("username") else "home"
    async with _state_lock(state):
        if current and await state.get_data() != data:
            raise ValueError(_STALE)
        await state.set_state(GiftInput.number)
        await state.set_data(data)
    await _show(message, state, data, _caption(product, prompt, data), kb(_nav(f"gft:{back}:{product}")))


def _promo_screen(data, prompt):
    product = data["product"]
    return _caption(product, prompt, data), kb(_nav(f"gft:review:{product}:{data['token']}"))


async def _error(message, state, data, reason, back):
    markup = kb([_PURCHASES], _nav(back))
    await _show(message, state, data, _caption(data["product"], f"⚠️ {reason}\n{_RETRY}",
                                              data.get("selection") or data), markup)


@dp.callback_query(F.data.startswith("gft:"))
async def gift_callback(cb, state):
    _, action, product, *args = cb.data.split(":")
    uid, message = cb.from_user.id, cb.message
    if (product not in _TITLES or await is_blocked(uid)
            or (action not in ("bill", "invoice", "cancel") and not await gift_shop.enabled(product))):
        await cb.answer("Услуга недоступна. " + _RETRY, show_alert=True)
        return
    alert = None
    card = None
    marker = None
    if action != "start":
        card = dict(chat=message.chat.id, msg=message.message_id, photo=bool(message.photo))
    try:
        if action in ("start", "home"):
            data = dict(product=product, card=card)
            async with _state_lock(state):
                await state.clear()
                await state.set_data(data)
            text, markup = await steam_menu() if product == "steam" else start_screen(product, cb.from_user.username)
            return await _show(message, state, data, text, markup)
        if action in ("bill", "invoice", "cancel"):
            order = await fk_get_order(args[0])
            if (not order or order["user_id"] != uid or not args[0].startswith("gft_")
                    or not (order.get("pack") or "").startswith(f"gft:{product}:")):
                raise ValueError(_STALE)
            if action == "cancel":
                alert = await _cancel_invoice(cb, order, args[0], product)
                return
            return await _order_status(cb, order, args[0], review=action == "bill")
        if action == "preview" and product == "steam":
            if args[0] != "custom":
                return await steam_recipient(message, state, args[0], card=card)
            return await _number(message, state, dict(product=product, card=card))
        if action == "other":
            data = dict(product=product, card=card)
            async with _state_lock(state):
                await state.set_state(GiftInput.recipient)
                await state.set_data(data)
            prompt = "Пришли логин Steam без пароля." if product == "steam" else "Пришли @username получателя одним сообщением."
            return await _show(message, state, data, _caption(product, prompt), kb(_nav(f"gft:home:{product}")))
        if action == "self" and product != "steam":
            return await choose(message, state, product, username(cb.from_user.username), card=card)
        data = await state.get_data()
        if data.get("product") != product or (data.get("card") and data["card"]["msg"] != message.message_id):
            raise ValueError(_STALE)
        if action in ("wallet", "amounts", "login", "number"):
            # Claim Back before awaiting quotes. A completed checkout owns its invoice.
            async with _state_lock(state):
                if data.get("oid") or data != await state.get_data() or data.get("checkout_method") == "coins":
                    raise ValueError(_STALE)
                await state.set_data(dict(data, token=uuid4().hex))
            name = data["username"]
            if action == "login":
                return await steam_recipient(message, state, data["quantity"], card=card, custom=data.get("custom"))
            if action == "wallet" or (action == "amounts" and product != "steam"):
                return await choose(message, state, product, name, card=card, other=data.get("other"),
                                    selection=data.get("selection"), promo=data.get("promo"))
            view = dict(product=product, username=name, token=uuid4().hex, card=card, other=data.get("other"))
            if product == "steam":
                view["currency"] = data["currency"]
            if action == "number":
                return await _number(message, state, view)
            async with _state_lock(state):
                await state.set_state(None)
                await state.set_data(view)
            return await _show(message, state, view, *(await steam_menu(name, view["currency"], view["token"])))
        if not args or data.get("token") != args[0]:
            raise ValueError(_STALE)
        if action == "currency" and product == "steam":
            token = uuid4().hex
            if args[1] not in gift_shop.CURRENCIES:
                raise ValueError(_STALE)
            async with _state_lock(state):
                if await state.get_data() != data:
                    raise ValueError(_STALE)
                if data.get("quantity"):
                    data["selection"] = {k: data.get(k) for k in ("quantity", "pay", "custom")}
                data = dict(data, currency=args[1], token=token)
                await state.set_data(data)
            if data.get("quantity"):
                return await confirm(message, uid, state, data, data["quantity"])
            return await _show(message, state, data, *(await steam_menu(data["username"], args[1], token)))
        if action in ("promo", "unpromo", "review") and product != "steam" and data.get("confirmation"):
            if action == "promo" and product in gift_shop._PROMO_KEYS:
                async with _state_lock(state):
                    if await state.get_data() != data:
                        raise ValueError(_STALE)
                    await state.set_state(GiftInput.promo)
                return await _show(message, state, data, *_promo_screen(data, "Пришли промокод одним сообщением."))
            if action == "unpromo":
                async with _state_lock(state):
                    if await state.get_data() != data:
                        raise ValueError(_STALE)
                    data = {k: v for k, v in data.items() if k not in ("promo", "percent")}
                    await state.set_data(data)
            return await confirm(message, uid, state, data, data["quantity"])
        if action == "custom":
            return await _number(message, state, data, current=True)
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
                marker = dict(product=product, username=data["username"], token=uuid4().hex,
                              checkout_method=method,
                              card=data.get("card"), other=data.get("other"), selection=data.get("selection"),
                              typed=data.get("typed"))
                if product == "steam":
                    marker["currency"] = data["currency"]
                if data.get("promo"):
                    marker["promo"] = data["promo"]
                await state.set_data(marker)
            result = await gift_shop.checkout(uid, dict(
                snapshot, method="sbp" if method == "mixed" else method, useCoins=use_coins,
                expCoins=snapshot["expCoins"] if use_coins else 0), card=marker["card"])
            if not result["ok"]:
                if product == "steam" and result.get("error") == "invalid_amount":
                    async with _state_lock(state):
                        if await state.get_data() != marker:
                            raise ValueError(_STALE)
                        marker = dict(marker, checkout_method=None)
                        await state.set_data(marker)
                        await state.set_state(GiftInput.number)
                    prompt = (f"⚠️ Сумма изменилась. Пришли сумму пополнения от {result['min']} "
                              f"до {result['max']} ₽.\n{_RETRY}")
                    return await _show(message, state, marker, _caption(product, prompt, marker),
                                       kb(_nav("gft:amounts:steam")))
                if result.get("error") not in ("price_changed", "stale", "promo"):
                    raise ValueError(result["msg"])
                notice = {"price_changed": "Баланс изменился.", "stale": "Цена обновилась.",
                          "promo": "Проверь сумму ещё раз."}[result["error"]]
                return await confirm(message, uid, state, marker, data["quantity"], notice=notice+"\n",
                                     refreshed=result if product == "steam" else None)
            if result["paidByCoins"] or result.get("paid"):
                # The worker owns the card after payment, including instant coin orders.
                return
            oid = result["orderId"]
            view = dict(snapshot, rest=result.get("rest", snapshot["expPrice"]))
            async with _state_lock(state):
                current = await state.get_data() == marker
                if current:
                    await state.set_data(dict(product=product, card=card, oid=oid))
            # If Back won, bind the invoice to a separate message, never to the new screen.
            sent = await _update_card(message.bot, uid, card if current else None, product,
                                      *_invoice(view, oid, result["url"]), message=message, oid=oid)
            await (await get_pool()).execute("UPDATE fk_orders SET client_msg_id=$2 WHERE order_id=$1 AND status='pending'",
                                            oid, sent["msg"])
    except Exception as exc:
        logging.warning("GiftAPI %s %s: %s", product, action, type(exc).__name__)
        if action in ("cancel", "bill", "invoice"):
            alert = "Не удалось обновить счёт. Проверь оплату ещё раз. Не плати повторно."
            return
        if marker and await state.get_data() != marker:
            alert = "Проверь оплату перед повторным заказом."
            return
        if str(exc) == _STALE:
            # A replay must not replace the user's new quote or an active invoice.
            alert = _STALE + " " + _RETRY
            return
        reason = "Не получилось проверить заказ."
        if action == "pay":
            reason += " Сначала проверь «Покупки». Если деньги списались, не плати повторно."
        current = await state.get_data()
        if current.get("product") != product or current.get("card") != card:
            current = dict(product=product, card=card)
        back = "amounts" if current.get("username") and action in ("pick", "custom", "pay") else "home"
        if action == "currency" and current.get("username"):
            back = "wallet"
        await _error(message, state, current, reason, f"gft:{back}:{product}")
    finally:
        try:
            await cb.answer(alert, show_alert=bool(alert))
        except Exception as exc:
            logging.info("Gift callback acknowledgement: %s", type(exc).__name__)


@dp.message(GiftInput.recipient, F.text, ~F.text.startswith("/"))
@dp.message(GiftInput.number, F.text, ~F.text.startswith("/"))
@dp.message(GiftInput.promo, F.text, ~F.text.startswith("/"))
async def gift_input(message, state):
    data = await state.get_data()
    uid = message.from_user.id
    if await is_blocked(uid):
        return
    try:
        await message.delete()
    except Exception as exc:
        logging.debug("Gift input deletion: %s", type(exc).__name__)
    product = data["product"]
    if await state.get_state() == GiftInput.promo.state:
        return await _promo_input(message, state, data, uid)
    recipient = await state.get_state() == GiftInput.recipient.state
    try:
        if recipient:
            parse = steam_login if product == "steam" else username
            await choose(message, state, product, parse(message.text), selection=data.get("selection"),
                         card=data.get("card"), other=True)
        else:
            n = message.text.strip()
            if product == "steam" and not data.get("username"):
                return await steam_recipient(message, state, n, card=data.get("card"), custom=True)
            await confirm(message, uid, state, data, n if product == "steam" else quantity(product, n), typed=True)
    except Exception as exc:
        logging.warning("GiftAPI input %s: %s", product, type(exc).__name__)
        back = f"gft:home:{product}"
        if recipient:
            reason = ("Проверь логин Steam. Нужен логин для входа, без пароля." if product == "steam"
                      else "Проверь @username. Используй от 5 до 32 латинских букв, цифры и _.")
            if data.get("selection", {}).get("custom"):
                back = "gft:preview:steam:custom"
        else:
            reason = "Проверь сумму пополнения." if product == "steam" else "Выбери пакет звёзд из списка."
            if data.get("username"):
                back = f"gft:amounts:{product}"
        if not isinstance(exc, ValueError):
            reason = "Не получилось проверить заказ."
        await _error(message, state, data, reason, back)


async def _promo_input(message, state, data, uid):
    code = gift_shop.promo_code(message.text)
    try:
        await gift_shop.promo_percent(uid, code, data["product"])
        async with _state_lock(state):
            if await state.get_data() != data:
                return
            data = dict(data, promo=code)
            await state.set_data(data)
        await confirm(message, uid, state, data, data["quantity"])
    except gift_shop.PromoError as exc:
        await _show(message, state, data, *_promo_screen(
            data, f"⚠️ {exc}. Пришли другой промокод или вернись к оплате."))
    except Exception as exc:
        logging.warning("GiftAPI promo %s: %s", data["product"], type(exc).__name__)
        await _error(message, state, data, "Не получилось проверить промокод.", f"gft:amounts:{data['product']}")


def _order_data(row, details):
    product = row["product"]
    data = dict(product=product, username=details.get("username") or details.get("account"),
                quantity=row["quantity"], expPrice=row["price_rub"])
    if product == "steam":
        data.update(currency=details["currency"], amount=details["amount"],
                    rate_note=details.get("rate_note"), expEstimate=gift_shop.steam_estimate(details))
    return data


async def _closed_invoice(cb, product, oid):
    # Release both the delivery target and the payment button cleanup target.
    await (await get_pool()).execute(
        "WITH closed AS (UPDATE fk_orders SET client_msg_id=NULL "
        "WHERE order_id=$1 AND user_id=$2 AND status IN ('pending','cancelled') RETURNING order_id) "
        "UPDATE giftapi_orders SET fields_json=fields_json-'card' "
        "WHERE fk_order_id IN (SELECT order_id FROM closed) AND user_id=$2",
        oid, cb.from_user.id)
    card = dict(chat=cb.message.chat.id, msg=cb.message.message_id, photo=bool(cb.message.photo))
    await _update_card(cb.bot, cb.from_user.id, card, product,
                       _caption(product, "Счёт отменён.", hint="Если деньги списались, напиши в поддержку."),
                       kb([("Новый заказ", f"gft:start:{product}")], [("‹ Главное меню", "new_main")]))


async def _cancel_invoice(cb, order, oid, product):
    from common import _web_pay_rollback, fk_check_order_status, fk_credit_paid_order
    uid = cb.from_user.id
    if order["status"] == "cancelled":
        return await _closed_invoice(cb, product, oid)
    if order["status"] != "pending" or not order["amount_rub"]:
        return "Счёт уже закрыт или платёж обрабатывается. Не плати повторно."
    checked = await fk_check_order_status(oid, for_cancel=True)
    status = (checked or {}).get("status")
    if status == "paid":
        await fk_credit_paid_order(oid, dict(user_id=uid, credits=0, amount=order["amount_rub"]),
                                   source="manual_check", checked=checked)
        return "Платёж обрабатывается. Не плати повторно."
    if status not in ("new", "failed", "cancelled") or checked.get("uncertain"):
        return "Не удалось проверить оплату. Счёт остаётся открыт. Попробуй ещё раз."
    await _web_pay_rollback(oid, uid, int(order.get("coins_spent") or 0))
    fresh = await fk_get_order(oid)
    if not fresh or fresh["status"] != "cancelled":
        return "Отмена не подтверждена. Проверь оплату ещё раз. Не плати повторно."
    await _closed_invoice(cb, product, oid)


async def _render_order(client, row, details, status, *, card=None, footer=None):
    from common import _order_ref_line
    oid = row["fk_order_id"]
    data = _order_data(row, details)
    ref = await _order_ref_line(oid)
    try:
        paid = gift_orders.paid_line(await fk_get_order(oid) or {})
        ref += f"\n👤 Покупатель: {await gift_orders.buyer(row['user_id'])}"
        ref += f"\n💳 {paid}" if paid else ""
    except Exception as exc:
        logging.warning("GiftAPI paid line: %s", type(exc).__name__)
    caption = _caption(row["product"], f"{status}\n{ref}", data, hint=footer)
    # Further delivery updates belong to this card. Open other sections separately.
    markup = kb([("🧾 Покупки", "profile_history:receipt"), ("‹ Главное меню", "new_main")])
    await _update_card(client, row["user_id"], card or details["card"], row["product"],
                       caption, markup, oid=oid)
    return True


# gift_orders calls client_card for paid, delayed, delivered and refunded orders.
# Delegate legacy orders, the WebApp and eSIM to their original notification path.
_default_client_card = gift_orders.client_card


async def _client_card(row, head, status, footer="", *, contact=False):
    if row["product"] in _TITLES:
        try:
            details = json.loads(row["fields_json"])
            if details.get("card"):
                title = "✅ Готово" if row["status"] == "completed" else f"{head}\n{status}"
                shown = await _render_order(gift_orders.bot, row, details, title, footer=footer)
                if not contact:   # правка карточки приходит без звука: о сбое пишем ещё и отдельно
                    return shown
        except Exception as exc:
            logging.warning("GiftAPI delivery card: %s", type(exc).__name__)
            if not contact:
                return False
    return await _default_client_card(row, head, status, footer, contact=contact)


gift_orders.client_card = _client_card


async def payment_status(cb, order, oid):
    try:
        return await _check_payment(cb, order, oid)
    except Exception as exc:
        product = (order.get("pack") or "").split(":")[1:2]
        if not product or product[0] not in _TITLES:
            raise
        logging.warning("GiftAPI payment check: %s", type(exc).__name__)
        card = dict(chat=cb.message.chat.id, msg=cb.message.message_id, photo=bool(cb.message.photo))
        caption = _caption(product[0], "⚠️ Не удалось проверить оплату. Не плати повторно.\n" + _RETRY)
        markup = kb([("Проверить оплату", f"check_pay:{oid}")],
                    [("‹ Назад", f"gft:bill:{product[0]}:{oid}"), ("Отмена", f"gft:cancel:{product[0]}:{oid}")])
        return await _update_card(cb.bot, cb.from_user.id, card, product[0], caption, markup, oid=oid)


async def _check_payment(cb, order, oid):
    from common import fk_check_order_status, fk_credit_paid_order
    provider = None
    if order["status"] == "pending":
        status = await fk_check_order_status(oid)
        provider = (status or {}).get("status")
        if provider == "paid":
            await fk_credit_paid_order(oid, {"user_id": cb.from_user.id, "credits": 0,
                                             "amount": order["amount_rub"]}, source="manual_check", checked=status)
    return await _order_status(cb, order, oid, provider=provider)


async def _order_status(cb, order, oid, *, provider=None, review=False):
    pool = await get_pool()
    row = await pool.fetchrow("SELECT * FROM giftapi_orders WHERE fk_order_id=$1", oid)
    if not row:
        return
    status = row["status"]
    fresh = await pool.fetchval("SELECT status FROM fk_orders WHERE order_id=$1", oid)
    failed = provider == "failed"
    if (row["product"] in _TITLES and status in ("pending", "cancelled") and fresh != "paid"
            and (fresh == "cancelled" or status == "cancelled" or provider == "cancelled")):
        return await _closed_invoice(cb, row["product"], oid)
    if failed:
        msg = "⚠️ Платёж не подтверждён. Если деньги списались, не плати повторно и напиши в поддержку.\n" + _RETRY
    elif row["payment_review_at"]:
        msg = "⏳ Платёж на проверке. Не плати повторно, мы напишем сюда."
    elif status in ("pending", "cancelled") and fresh not in (None, "pending", "paid"):
        msg = "⚠️ Счёт закрыт, оплата по нему больше не принимается. " + _RETRY
    elif status == "pending":
        msg = "Платёж пока не виден. Проверь через минуту."
    elif status == "completed":
        msg = "✅ Готово"
    else:
        msg = "⏳ " + gift_orders.stage(status)[1]
        if status == "supplier_refunded" and gift_orders.problem_text(row["product"]):
            msg += "\n" + gift_orders.problem_text(row["product"])
    if row["product"] not in _TITLES:
        return await cb.message.answer(f"{gift_orders.title(row)}\n{msg}", reply_markup=kb([_PURCHASES]))
    details = json.loads(row["fields_json"])
    card = details.get("card") or dict(chat=cb.message.chat.id, msg=cb.message.message_id,
                                       photo=bool(cb.message.photo))
    if status == "pending" and fresh == "pending" and not (failed or row["payment_review_at"]):
        data = dict(_order_data(row, details), rest=order["amount_rub"])
        caption, markup = _invoice(data, oid, row["checkout_url"], review=review,
                                   notice="" if review else msg+"\n")
        return await _update_card(cb.bot, row["user_id"], card, row["product"], caption, markup, oid=oid)
    return await _render_order(cb.bot, row, details, msg, card=card)


FIELDS = {"rate": "Общий курс с NS.Gifts, ₽", "markup": "Общая наценка, %",
          "stars": "Наценка Stars, %", "premium": "Наценка Premium, %", "threshold": "Порог баланса, $",
          "steam": "Наценка Steam, %", "steamAdj": "Поправка к курсу Steam, %",
          "steamMin": "Минимум Steam, ₽", "steamMax": "Максимум Steam, ₽",
          "card": "Наценка за выпуск карты, %",
          "esim": "Наценка eSIM, %", "esimMinMargin": "Минимальная наценка eSIM, ₽",
          "esimPopular": "Популярные eSIM"}


async def owner_menu(message):
    cfg = await gift_shop.settings()
    try:
        info = await gift_shop.diagnostics("balance")
    except Exception:
        info = "Баланс недоступен. Проверь подключение."
    rows = [[(f"{text} · {cfg[k] or 'общая'}", "adm_gft:set:"+k)] for k, text in FIELDS.items()]
    for key in (*PRESETS, "card", "esim", "esimNotify"):
        on = cfg[key+"On"] == "1"
        name = {"card": "Выпуск карты", "esim": "eSIM", "esimNotify": "Уведомления eSIM"}.get(key, key.title())
        rows.append([(name + (" · 🟢 вкл" if on else " · ⚪ выкл"),
                      f"adm_gft:switch:{key}:{int(not on)}")])
    rows.extend([[("Проблемные заказы", "adm_gft:problems")],
                 [("Каталог GiftAPI", "adm_gft:catalog"), ("Проверка связи", "adm_gft:check")],
                 [("🔍 Steam: диагностика", "adm_gft:steam")],
                 [("🔍 eSIM: диагностика", "adm_gft:esim")],
                 [("← Админка", "adm_back")]])
    await message.answer(f"⭐ GiftAPI\n{info}\n{await gift_shop.cards.diagnostics()}\n{await gift_shop.cbr_info()}\n\nНажми на параметр, чтобы изменить его.", reply_markup=kb(*rows))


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
